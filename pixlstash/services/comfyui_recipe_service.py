"""Recipe replay: pre-flighting an embedded ComfyUI prompt graph (Remix v1.9).

"Recipe mode" replays the API-format ``prompt`` chunk a generated image carries -
the graph the ComfyUI server actually executed - against the user's *current*
ComfyUI. That install may have moved on: a custom node pack uninstalled, a
checkpoint renamed, a LoRA deleted. Submitting blind produces an opaque 400 from
``POST /prompt``; pre-flighting against ``GET /object_info`` lets us say which
node class or which model file is missing before the user waits.

Two rules govern everything here:

- **Report honestly, never guess.** A check we cannot make (ComfyUI unreachable,
  a widget whose options ComfyUI does not enumerate) is reported as *unchecked*,
  not as *passing* and not as *missing*. A spurious "missing model" is worse than
  no check at all, because it blocks a run that would have worked.
- **Pre-flight is advisory, not authoritative.** ``POST /prompt``'s structured
  ``node_errors`` remains the backstop; ComfyUI is the only thing that truly
  knows whether a graph will validate.
"""

from __future__ import annotations

import json
import math
import random
import re
import threading
from concurrent.futures import Future
from copy import deepcopy
from graphlib import CycleError, TopologicalSorter
from typing import Any, Callable

import requests

from pixlstash.pixl_logging import get_logger
from pixlstash.services import comfy_cloud
from pixlstash.services.comfyui_ui_graph import control_by_name
from pixlstash.services.workflow_hash import (
    MODEL_EXTENSIONS,
    SHELF_ID_FIELD,
    is_link,
    normalized_filename,
    reduce_api_graph,
)

logger = get_logger(__name__)

OBJECT_INFO_TIMEOUT_S = 15.0
# The /object_info GETs in flight, by URL: a request arriving while one is out
# waits for that answer instead of asking ComfyUI again (see fetch_object_info).
_object_info_inflight: dict[str, Future] = {}
_object_info_inflight_lock = threading.Lock()

# ComfyUI's own seed ceiling for the core sampler nodes. Note this is 64-bit,
# NOT the 32-bit limit the t2i endpoint validates against: the shipped
# FLUX.2 Klein 9B Edit template ships noise_seed 432262096973502, which a
# 32-bit check would reject as invalid on our own built-in.
MAX_SEED_64 = 2**64 - 1

# Depth guard for following a seed link through passthrough primitives.
_MAX_SEED_LINK_DEPTH = 4

# Classes that merely *carry* an int and hand it to a real consumer. They are
# never scanned directly (see detect_seed_targets) because their
# control_after_generate flag is unconditional and would otherwise make us
# randomize width/height primitives.
SEED_PASSTHROUGH_CLASSES = frozenset({"PrimitiveInt", "SeedNode", "Seed"})

# ComfyUI's nodes that write a picture. ``SaveImageWebsocket`` is not one: it
# writes no file and leaves nothing in the prompt's history.
PICTURE_SAVE_CLASSES = frozenset({"SaveImage", "SaveImageAdvanced"})

# Nodes that write a video or an animation: ComfyUI's own four, and
# VideoHelperSuite's combine. Each takes a ``filename_prefix`` and reports the
# file it wrote in the prompt's history, as ``SaveImage`` does.
VIDEO_SAVE_CLASSES = frozenset(
    {
        "SaveVideo",
        "SaveWEBM",
        "SaveAnimatedWEBP",
        "SaveAnimatedPNG",
        "VHS_VideoCombine",
    }
)

# The savers that write a file under their own ``filename_prefix`` and report
# it in the prompt's history, for PixlStash to download.
FILE_SAVE_NODE_CLASSES = PICTURE_SAVE_CLASSES | VIDEO_SAVE_CLASSES

# Nodes that end a graph with a picture or video PixlStash can end up owning:
# either a written file it collects from ComfyUI's history, or a
# ComfyUI-PixlStash saver that uploads into the vault itself. A graph with none
# of these produces no importable output no matter how long it runs. The one
# list for "does this graph save anything" and "whose files are collected".
SAVE_NODE_CLASSES = FILE_SAVE_NODE_CLASSES | {
    "PixlStashPictureSaver",
    "PixlStashVideoSaver",
}

# Fields naming a file in ComfyUI's *input* directory rather than a model.
# Kept separate from MODEL_FILENAME_FIELDS: ComfyUI validates these by file
# existence (their VALIDATE_INPUTS suppresses combo checking entirely), the fix
# is a re-upload rather than a download, and calling one a "missing model"
# sends the user hunting for something to install.
INPUT_IMAGE_FIELDS: dict[str, tuple[str, ...]] = {
    "LoadImage": ("image",),
    "LoadImageMask": ("image",),
    "LoadImageOutput": ("image",),
}

# The input a core LoRA loader names its file in, and the ones a
# ComfyUI-PixlStash loader names it by digest in. Together they are the whole
# rule for detect_lora_targets - see its docstring for why this is a field
# name and not a class list. The numbered form is how a stacker spells its
# second and third slot (`lora_name_2`), and each of those is a slot of its own.
# ComfyUI's own stack loaders (`LoadLoraModel`, `LoadLoraTextEncoder`) repeat a
# group of widgets instead and name each row by the group and its number:
# `loras.0.lora_name`.
LORA_FILENAME_FIELD_RE = re.compile(r"^(?:[^.]+\.\d+\.)?lora_name(_\d+)?$")
LORA_DIGEST_FIELDS = ("adapter_sha256", "lora_sha256")
# The same names as a PATTERN, for the different question "is this widget a
# LoRA slot at all?" - which `workflow_identity.is_lora_widget` asks of a
# widget it already has, and which has to cover the numbered spelling because
# `workflow_hash.SHA256_FIELD_RE` keys one as an asset. A digest slot missed
# here lands in the card key with no mark check, so swapping a character LoRA
# forks the workflow into a new card - the error `guess_mark`'s
# precision-beats-recall rule exists to prevent.
#
# Deliberately NOT what `detect_lora_targets` above reads a node's FIRST
# digest slot by: that is one slot whatever the pack spelled it, and it says
# so. Its numbered rows are `_NUMBERED_DIGEST_FIELD_RE`, below.
LORA_DIGEST_FIELD_RE = re.compile(r"^(adapter|lora)_sha256(_\d+)?$")
# A digest row past a node's first: `PixlStashMultiAdapterLoader` holds one
# adapter per row (`adapter_sha256`, `adapter_sha256_2`, ...), each a slot.
_NUMBERED_DIGEST_FIELD_RE = re.compile(r"^(adapter|lora)_sha256_\d+$")
# The loader with several digest rows. A row can be emptied and the node still
# runs: with every row empty it passes MODEL and CLIP straight through.
PIXLSTASH_MULTI_ADAPTER_LOADER = "PixlStashMultiAdapterLoader"

# How hard a LoRA slot is applied, reported beside it. ``strength`` is the
# model-only loaders' single widget, so it fills ``model`` when the two-widget
# spelling is absent rather than becoming a third key nobody reads.
_LORA_STRENGTH_FIELDS = (("model", "strength_model"), ("clip", "strength_clip"))

# The ComfyUI-PixlStash loader: LoraLoader's signature with the file named by
# digest, so it can go where ComfyUI does not have the file by name (#1376).
PIXLSTASH_ADAPTER_LOADER = "PixlStashAdapterLoader"

# The two loaders of the pack that name a row by its id: a picture of a
# library, a checkpoint of a shelf. Ids start at 1 in every library and on
# every shelf, so beside each id is a widget that says whose it is (#1912),
# and an id read back out of a picture is trusted only when that names this
# library or this shelf (`comfyui_service.own_picture_ids`,
# `own_checkpoint_id`). Both widgets are written by the node's picker and by
# PixlStash wherever it writes the id (`swap_in_pack_nodes`, a run's own
# feed), and by nothing else.
PIXLSTASH_PICTURE_LOADER = "PixlStashPictureLoader"
PICTURE_LOADER_IDS = "picture_ids"
# The uuid of the library the ids are from.
PICTURE_LOADER_LIBRARY = "library"
PIXLSTASH_CHECKPOINT_LOADER = "PixlStashCheckpointLoader"
CHECKPOINT_LOADER_ID = "checkpoint_id"
# The id of the shelf the row is on (`model_shelf_service.shelf_uuid`). Never
# the file's name: a widget holding `x.safetensors` reads as a second model to
# every walker that finds models by their extension.
CHECKPOINT_LOADER_SHELF = "shelf"
# The cast a diffusion model's loader applies to its weights (`UNETLoader`'s
# `weight_dtype`). A pack from before it has no such widget, so it cannot
# stand in for a loader that casts.
CHECKPOINT_LOADER_CAST = "weight_dtype"

# The ComfyUI-PixlStash ControlNet loader: core `ControlNetLoader`'s one
# output with the file named by digest, so it can fetch one ComfyUI lacks.
PIXLSTASH_CONTROLNET_LOADER = "PixlStashControlNetLoader"
CONTROLNET_LOADER_DIGEST = "control_net_sha256"

# The ComfyUI-PixlStash upscale model loader, the same for `UpscaleModelLoader`.
PIXLSTASH_UPSCALE_MODEL_LOADER = "PixlStashUpscaleModelLoader"
UPSCALE_MODEL_LOADER_DIGEST = "upscale_model_sha256"

# How to get the ComfyUI-PixlStash node pack, ending every sentence that
# refuses for want of it. The frontend's copy is PIXLSTASH_PACK_INSTALL in
# frontend/src/utils/runReasons.js.
PIXLSTASH_PACK_INSTALL_HINT = (
    'Install ComfyUI-PixlStash from ComfyUI Manager (search "PixlStash") or '
    "from github.com/Pikselkroken/ComfyUI-PixlStash, then restart ComfyUI."
)

# Loader input fields that hold a model FILE NAME, keyed by the node's own
# `class_type`. Checks are filename-level only: we compare the graph's value
# against the combo list ComfyUI advertises for that field. Anything not listed
# here is simply not checked - this map is deliberately conservative, because a
# false "missing" is worse than a missed check.
MODEL_FILENAME_FIELDS: dict[str, tuple[str, ...]] = {
    "CheckpointLoaderSimple": ("ckpt_name",),
    "CheckpointLoader": ("ckpt_name", "config_name"),
    "CheckpointLoaderNF4": ("ckpt_name",),
    "UNETLoader": ("unet_name",),
    "UnetLoaderGGUF": ("unet_name",),
    "UNETLoaderGGUF": ("unet_name",),
    "DiffusersLoader": ("model_path",),
    "LoraLoader": ("lora_name",),
    "LoRALoader": ("lora_name",),
    "LoraLoaderModelOnly": ("lora_name",),
    "LoRALoaderModelOnly": ("lora_name",),
    "LoraLoaderGGUF": ("lora_name",),
    "VAELoader": ("vae_name",),
    "CLIPLoader": ("clip_name",),
    "DualCLIPLoader": ("clip_name1", "clip_name2"),
    "TripleCLIPLoader": ("clip_name1", "clip_name2", "clip_name3"),
    "CLIPVisionLoader": ("clip_name",),
    "ControlNetLoader": ("control_net_name",),
    "DiffControlNetLoader": ("control_net_name",),
    "StyleModelLoader": ("style_model_name",),
    "GLIGENLoader": ("gligen_name",),
    "UpscaleModelLoader": ("model_name",),
    "HypernetworkLoader": ("hypernetwork_name",),
    "PhotoMakerLoader": ("photomaker_model_name",),
    # The GGUF pack's CLIP loaders, siblings of `UnetLoaderGGUF` above.
    "CLIPLoaderGGUF": ("clip_name",),
    "DualCLIPLoaderGGUF": ("clip_name1", "clip_name2"),
    "TripleCLIPLoaderGGUF": ("clip_name1", "clip_name2", "clip_name3"),
}

# The node pack a clone onto GGUF files needs, and each core loader's GGUF
# counterpart in it: the same outputs, the same file fields, minus the inputs
# only the core loader takes (with what a core loader gets for them back).
GGUF_PACK = "ComfyUI-GGUF"
_GGUF_LOADERS: dict[str, tuple[str, dict]] = {
    "UNETLoader": ("UnetLoaderGGUF", {"weight_dtype": "default"}),
    "CLIPLoader": ("CLIPLoaderGGUF", {"device": "default"}),
    "DualCLIPLoader": ("DualCLIPLoaderGGUF", {"device": "default"}),
    "TripleCLIPLoader": ("TripleCLIPLoaderGGUF", {}),
}
# Only the UNET loader goes back: the GGUF pack's CLIP loaders read
# safetensors too, and its UNET loader reads nothing else.
_GGUF_UNET_LOADERS = frozenset({"UnetLoaderGGUF", "UNETLoaderGGUF"})

# ComfyUI-MultiGPU wraps a loader to add device placement and names the wrapper
# after it: `UNETLoaderDisTorch2MultiGPU` is `UNETLoader` plus placement inputs.
# Every suffixed class whose base is in the map above keeps the base's field
# names (23 of 23 on a live install, #1440), so the base's fields are used. A
# suffix on a base the map does not know resolves to nothing: the rule extends
# the map and can never invent a field. Longest suffix first, so the earliest
# match strips the whole of it.
_MULTIGPU_SUFFIX_RE = re.compile(r"(?:DisTorch2MultiGPU|DisTorchMultiGPU|MultiGPU)$")


def model_filename_fields(class_type: str) -> tuple[str, ...]:
    """The fields of *class_type* that hold a model file name, or ``()``.

    :data:`MODEL_FILENAME_FIELDS`, plus a ComfyUI-MultiGPU wrapper resolved to
    the loader it wraps. Every reader of the map goes through this, so the
    pre-flight, the parameters and a card's model chips agree on which loaders
    they can read.
    """
    fields = MODEL_FILENAME_FIELDS.get(class_type)
    if fields is not None:
        return fields
    base = _MULTIGPU_SUFFIX_RE.sub("", class_type)
    if base and base != class_type:
        return MODEL_FILENAME_FIELDS.get(base, ())
    return ()


def fetch_object_info(base_url: str) -> dict:
    """Return ComfyUI's ``GET /object_info`` map, keyed by node class name.

    **Requests arriving together share one GET.** ComfyUI builds the map per
    request and serially, so the Edit tab's pre-flights (one per card, six at a
    time from a browser) cost six builds of a multi-megabyte answer in a row.
    Nothing outlives the GET: a request after it finishes asks ComfyUI again,
    so the answer is still what ComfyUI has now. Each caller parses its own
    copy, because callers edit the map they are handed. (The one map the
    routes keep for a minute, ``routes/comfyui._read_object_info`` with
    ``cached``, is the exception: its readers share it and must not.)

    Args:
        base_url: The ComfyUI base URL, without a trailing slash.

    Returns:
        The parsed ``{class_name: node_spec}`` mapping.

    Raises:
        RuntimeError: When ComfyUI is unreachable or answers with something
            that is not a JSON object. The caller turns this into an
            *unchecked* pre-flight rather than a failure.
    """
    with _object_info_inflight_lock:
        shared = _object_info_inflight.get(base_url)
        if shared is None:
            mine = _object_info_inflight[base_url] = Future()
    if shared is not None:
        text, own = shared.result()
    else:
        try:
            text = _get_object_info_text(base_url)
            own = comfy_cloud.own_models() if comfy_cloud.is_cloud(base_url) else []
        except BaseException as exc:
            # Every waiter is released, but a shutdown signal is this thread's
            # own: the others are told the fetch failed, not interrupted.
            mine.set_exception(
                exc if isinstance(exc, Exception) else RuntimeError(repr(exc))
            )
            raise
        else:
            mine.set_result((text, own))
        finally:
            with _object_info_inflight_lock:
                _object_info_inflight.pop(base_url, None)
    try:
        payload = json.loads(text)
    except ValueError as exc:
        logger.warning("ComfyUI object_info returned invalid JSON from %s", base_url)
        raise RuntimeError("ComfyUI returned invalid JSON for /object_info") from exc
    if not isinstance(payload, dict):
        logger.warning(
            "ComfyUI object_info returned %s, expected an object",
            type(payload).__name__,
        )
        raise RuntimeError("ComfyUI returned an unexpected /object_info shape")
    if own:
        _list_own_models(payload, own)
    return payload


def _list_own_models(object_info: dict, own: list[tuple[str, str]]) -> None:
    """Add *own*, ``(folder, name)`` pairs, to each loader that reads the folder.

    Comfy Cloud's map leaves out the models in the account's own library, and
    everything that asks whether a model is there reads this map.
    """
    # Here, not at the top: workflow_run_service imports this module.
    from pixlstash.services.workflow_run_service import model_folder

    by_folder: dict[str, list[str]] = {}
    for folder, name in own:
        by_folder.setdefault(folder, []).append(name)
    for class_type, spec in object_info.items():
        declared = spec.get("input") if isinstance(spec, dict) else None
        for group in ("required", "optional"):
            fields = declared.get(group) if isinstance(declared, dict) else None
            for field, entry in (fields if isinstance(fields, dict) else {}).items():
                names = by_folder.get(model_folder(class_type, field))
                if not names or not isinstance(entry, list) or not entry:
                    continue
                listed = entry[0]  # V1; V3 keeps the list in the options
                if listed == "COMBO" and len(entry) > 1 and isinstance(entry[1], dict):
                    listed = entry[1].get("options")
                if isinstance(listed, list):
                    listed += [name for name in names if name not in listed]


def _get_object_info_text(base_url: str) -> str:
    """The body of one ``GET /object_info``, unparsed."""
    # Here, not at the top: comfyui_service imports this module.
    from pixlstash.services.comfyui_service import NO_PROXY

    if comfy_cloud.is_cloud(base_url):
        return comfy_cloud.object_info_text(OBJECT_INFO_TIMEOUT_S)
    url = f"{base_url}/object_info"
    try:
        response = requests.get(
            url,
            timeout=OBJECT_INFO_TIMEOUT_S,
            allow_redirects=False,
            proxies=NO_PROXY,
        )
    except requests.ReadTimeout as exc:
        # Connected but no answer: ComfyUI is running and stuck or swamped,
        # which "could not reach" would send the owner looking for a server
        # that is not down.
        logger.warning("ComfyUI object_info request timed out (%s): %s", url, exc)
        raise RuntimeError(
            f"ComfyUI at {base_url} did not answer within "
            f"{OBJECT_INFO_TIMEOUT_S:g} seconds. It is running but stuck or "
            "too busy; if it stays that way, restart it."
        ) from exc
    except requests.RequestException as exc:
        logger.warning("ComfyUI object_info request failed (%s): %s", url, exc)
        raise RuntimeError(f"Could not reach ComfyUI at {base_url}") from exc
    if response.status_code >= 300:
        detail = (response.text or "").strip()[:200]
        logger.warning(
            "ComfyUI object_info failed: url=%s status=%s detail=%s",
            url,
            response.status_code,
            detail,
        )
        raise RuntimeError(f"ComfyUI answered {response.status_code} for /object_info")
    return response.text


def find_input_spec(node_spec: Any, field: str) -> tuple[Any, dict] | None:
    """Return ``(type_field, opts)`` for *field* in an ``object_info`` node spec.

    ``object_info[class]["input"]` splits into ``required`` / ``optional`` /
    ``hidden`` groups; only the first two carry values a graph sets.

    A row of a repeated group (``loras.0.lora_name``) is declared once, in the
    template of its group.

    Returns:
        The raw spec pair, or ``None`` when the field is not declared.
    """
    if not isinstance(node_spec, dict):
        return None
    inputs = node_spec.get("input")
    if not isinstance(inputs, dict):
        return None
    found = _declared_input(inputs, field)
    row = re.fullmatch(r"([^.]+)\.\d+\.([^.]+)", field) if found is None else None
    if row is None:
        return found
    repeated = _declared_input(inputs, row.group(1))
    template = repeated[1].get("template") if repeated is not None else None
    if not isinstance(template, dict):
        return None
    return _declared_input(template, row.group(2))


def _declared_input(inputs: dict, field: str) -> tuple[Any, dict] | None:
    """The spec pair *inputs* declares under the name *field*, or ``None``."""
    for group in ("required", "optional"):
        group_spec = inputs.get(group)
        if not isinstance(group_spec, dict) or field not in group_spec:
            continue
        entry = group_spec[field]
        if not isinstance(entry, (list, tuple)) or not entry:
            return None
        opts = entry[1] if len(entry) > 1 and isinstance(entry[1], dict) else {}
        return entry[0], opts
    return None


def _combo_options(node_spec: Any, field: str) -> list[str] | None:
    """Return the enumerated string options for *field*, or ``None``.

    ComfyUI serialises a combo widget in **two** shapes, and both are live in a
    current install - ``UpscaleModelLoader`` is already on the second:

    - **V1** ``[["a.safetensors", "b.safetensors"], {opts}]`` - the option list
      *is* the type field.
    - **V3** ``["COMBO", {"options": [...], ...}]`` - the list moved into opts.

    This mirrors ComfyUI's own branch in ``execution.py`` (``isinstance(
    input_type, list) or input_type == io.Combo.io_type``). Reading only the V1
    shape would silently stop checking every V3-migrated loader.

    ``None`` means "not enumerable", and is deliberately returned for:

    - a plain type name (``"INT"``, ``"MODEL"``) - not a filename at all;
    - a ``remote`` combo, whose options ComfyUI leaves empty in ``object_info``
      and fills from a URL at runtime, so the embedded list proves nothing;
    - an empty list, which ComfyUI emits both for "nothing installed" and for
      lists it populates lazily. Treating that as "everything is missing" would
      flag a whole graph on a healthy server.
    """
    found = find_input_spec(node_spec, field)
    if found is None:
        return None
    type_field, opts = found
    if opts.get("remote"):
        # Lazily fetched by the frontend; the embedded list is not the truth.
        return None
    if isinstance(type_field, (list, tuple)):
        options = type_field  # V1
    elif type_field == "COMBO":
        options = opts.get("options")  # V3
        if not isinstance(options, (list, tuple)):
            return None
    else:
        return None
    values = [opt for opt in options if isinstance(opt, str)]
    return values or None


# ComfyUI's own loaders, which read their model folder on every
# ``object_info``: an empty list from one of these means the folder holds
# nothing, never "filled in later". Custom packs are left out because their
# lists may be lazy (see :func:`_combo_options`).
CORE_FOLDER_LOADERS = frozenset(
    {
        "CheckpointLoaderSimple",
        "CheckpointLoader",
        "UNETLoader",
        "LoraLoader",
        "LoraLoaderModelOnly",
        "LoadLoraModel",
        "LoadLoraTextEncoder",
        "VAELoader",
        "CLIPLoader",
        "DualCLIPLoader",
        "TripleCLIPLoader",
        "CLIPVisionLoader",
        "ControlNetLoader",
        "DiffControlNetLoader",
        "StyleModelLoader",
        "GLIGENLoader",
        "UpscaleModelLoader",
        "HypernetworkLoader",
        "PhotoMakerLoader",
    }
)


def _lists_nothing(node_spec: Any, field: str) -> bool:
    """Whether *field* is a combo whose embedded option list is empty."""
    found = find_input_spec(node_spec, field)
    if found is None:
        return False
    type_field, opts = found
    if opts.get("remote"):
        return False
    if type_field == "COMBO":
        type_field = opts.get("options")
    return isinstance(type_field, (list, tuple)) and not any(
        isinstance(opt, str) for opt in type_field
    )


def listed_options(
    object_info: dict | None, class_type: str, field: str
) -> list[str] | None:
    """What ComfyUI lists for one loader field, or ``None`` when it cannot say.

    ``None`` for no ``object_info``, a class it does not declare, or a field it
    does not enumerate (see :func:`_combo_options`): each means "unchecked".
    ``[]`` only for a model field of a :data:`CORE_FOLDER_LOADERS` loader that
    lists nothing: that folder is empty, so every file it is asked for is
    missing.
    """
    if object_info is None:
        return None
    spec = object_info.get(class_type)
    options = _combo_options(spec, field)
    if (
        options is None
        and class_type in CORE_FOLDER_LOADERS
        and (
            field in MODEL_FILENAME_FIELDS.get(class_type, ())
            or LORA_FILENAME_FIELD_RE.match(field)
        )
        and _lists_nothing(spec, field)
    ):
        return []
    return options


def _normalize_filename(value: str) -> str:
    """Return *value* with path separators unified.

    ComfyUI builds combo entries with ``os.path.relpath``, so the same model
    lists as ``SDXL\\base.safetensors`` on a Windows host and
    ``SDXL/base.safetensors`` on Linux. A recipe generated on one and replayed
    on the other would otherwise read as a missing model that is right there.
    """
    return value.replace("\\", "/")


def _matching_option(value: str, options: list[str]) -> str | None:
    """The advertised option *value* names, in **ComfyUI's own spelling**.

    :func:`_match_option` answers "is this loadable" and normalizes separators to
    do it, which is right for a check and not enough for a patch: a caller about
    to write the value into a graph has to write the string this install actually
    lists, because ComfyUI compares exactly. Case is not folded, for the same
    reason ``_match_option`` reports a case-only difference as a miss.

    Returns ``None`` when no option matches, so a caller can loop candidates.
    """
    normalized = _normalize_filename(value)
    for option in options:
        if _normalize_filename(option) == normalized:
            return option
    return None


def _match_option(value: str, options: list[str]) -> str | None:
    """Return ``None`` if *value* is present, else a note on the near-miss.

    Separator differences are not a mismatch (see :func:`_normalize_filename`).
    A case-only difference IS a real failure on a case-sensitive host - ComfyUI
    compares exactly - but saying "present under a different case" is far more
    actionable than "missing", so it is reported as its own kind of miss.
    """
    normalized = _normalize_filename(value)
    normalized_options = {_normalize_filename(opt): opt for opt in options}
    if normalized in normalized_options:
        return None
    lowered = {key.lower(): key for key in normalized_options}
    candidate = lowered.get(normalized.lower())
    if candidate is not None:
        return f"present under a different case: {normalized_options[candidate]}"
    return "not available in this ComfyUI"


def collect_node_classes(prompt_graph: dict) -> list[str]:
    """Return the distinct ``class_type`` names *prompt_graph* would execute.

    This is a **security** disclosure, not a statistic. The graph is authored by
    whoever made the image file, not by the owner replaying it, and PixlStash's
    premise is importing images from elsewhere. What that graph can do on the
    owner's ComfyUI is bounded only by which node packs are installed, so the
    owner - the only trust anchor in the loop - has to be able to see *which*
    node classes will run before approving the run. A node *count* does not
    answer that question; the class list does.

    Sorted case-insensitively for a stable, scannable list: the graph's own key
    order is ComfyUI's internal node ids and carries no meaning for a reader.

    Args:
        prompt_graph: The API-format graph, sanitized or raw.

    Returns:
        The distinct class names, sorted. Empty for a junk or empty graph.
    """
    classes: set[str] = set()
    for node in (prompt_graph or {}).values():
        if not isinstance(node, dict):
            continue
        class_type = node.get("class_type")
        if isinstance(class_type, str) and class_type:
            classes.add(class_type)
    return sorted(classes, key=lambda name: (name.lower(), name))


def preflight_prompt(prompt_graph: dict, object_info: dict) -> dict:
    """Check *prompt_graph* against *object_info* and report what is missing.

    Four checks, each deliberately narrow, each reported in its own bucket so
    the UI can say *what kind* of thing is wrong:

    1. **Node classes** (``missing_node_classes``) - a ``class_type`` that is
       not a key of ``object_info`` cannot run. This one is exact.
    2. **Model filenames** (``missing_models``) - for the loader fields in
       :data:`MODEL_FILENAME_FIELDS`, a literal string value absent from
       ComfyUI's advertised combo list. Node references (``[node_id, slot]``)
       are skipped: computed at run time, not filenames. Non-enumerable fields
       are skipped and counted in ``unchecked_fields``, so a mostly-skipped
       check cannot masquerade as a clean bill of health. A model-shaped
       value (a model file extension) on a loader the map does not cover is
       counted in ``unchecked_models`` for the same reason.
    3. **Input images** (``missing_input_images``) - a recipe's ``LoadImage``
       names whatever sat in *that* ComfyUI's ``input/`` directory when the
       image was generated, which is usually gone. This is a separate bucket
       because it is a different problem with a different fix, and because
       ComfyUI itself validates it by file existence rather than against the
       combo list. Never reported as a "missing model".
    4. **Output nodes** (``has_save_image``) - a graph with nothing that writes
       a picture or a video runs to completion and imports nothing. Catching it here saves
       the user the full generation wait for an empty result.

    Args:
        prompt_graph: The API-format graph.
        object_info: The map from :func:`fetch_object_info`.

    Returns:
        A dict with the four buckets above plus ``ok`` (True only when all
        three missing-lists are empty), ``checked``, ``unchecked_fields`` and
        ``unchecked_models``.
    """
    missing_classes: list[str] = []
    missing_models: list[dict] = []
    missing_input_images: list[dict] = []
    unchecked_fields = 0
    unchecked_models = 0
    seen_classes: set[str] = set()
    has_save_image = False

    for node_id, node in (prompt_graph or {}).items():
        if not isinstance(node, dict):
            continue
        class_type = node.get("class_type")
        if not isinstance(class_type, str) or not class_type:
            continue
        if class_type in SAVE_NODE_CLASSES:
            has_save_image = True

        if class_type not in object_info:
            if class_type not in seen_classes:
                seen_classes.add(class_type)
                missing_classes.append(class_type)
            # Without a spec there is nothing to check its filenames against.
            # Reporting its inputs too would turn one missing node pack into a
            # page of scary findings.
            continue

        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue

        if class_type in INPUT_IMAGE_FIELDS:
            for field in INPUT_IMAGE_FIELDS[class_type]:
                value = inputs.get(field)
                if not isinstance(value, str) or not value:
                    continue
                options = _combo_options(object_info.get(class_type), field)
                if options is None:
                    unchecked_fields += 1
                    continue
                if _match_option(value, options) is not None:
                    missing_input_images.append(
                        {
                            "node_id": str(node_id),
                            "class_type": class_type,
                            "field": field,
                            "value": value,
                        }
                    )
            continue

        fields = list(model_filename_fields(class_type))
        # Stackers spell their extra slots `lora_name_2`, `lora_name_3`, …;
        # unlike the core loader, their class gives no fixed field list. Read
        # the actual graph inputs so the pre-flight and the later bypass see
        # the same missing adapters.
        fields.extend(
            field
            for field in inputs
            if LORA_FILENAME_FIELD_RE.match(str(field)) and field not in fields
        )
        for field in fields:
            value = inputs.get(field)
            if not isinstance(value, str) or not value:
                # Missing, or wired from another node - not a literal filename.
                continue
            options = listed_options(object_info, class_type, field)
            if options is None:
                unchecked_fields += 1
                continue
            note = _match_option(value, options)
            if note is not None:
                missing_models.append(
                    {
                        "node_id": str(node_id),
                        "class_type": class_type,
                        "field": field,
                        "value": value,
                        "note": note,
                    }
                )
        # A model-shaped value on a loader the map does not cover was never
        # looked at. Counted, so "no missing models" is read against how many
        # models went unchecked rather than as a clean bill of health.
        unchecked_models += sum(
            1
            for field, value in inputs.items()
            if field not in fields
            and isinstance(value, str)
            and value.lower().endswith(MODEL_EXTENSIONS)
        )

    return {
        "ok": not missing_classes and not missing_models and not missing_input_images,
        "checked": True,
        "missing_node_classes": missing_classes,
        "missing_models": missing_models,
        "missing_input_images": missing_input_images,
        "has_save_image": has_save_image,
        "unchecked_fields": unchecked_fields,
        "unchecked_models": unchecked_models,
    }


def advertised_model_names(object_info: dict) -> set[str]:
    """Every model filename this ComfyUI says it can load, normalized.

    The question "does that ComfyUI read this file" answered by the only party
    who knows: the combo lists ComfyUI publishes for the loader fields in
    :data:`MODEL_FILENAME_FIELDS`. PixlStash holds a ComfyUI **URL** and no path
    to its ``models/`` tree, so comparing registered folders against it is not
    available - and would be the wrong answer anyway, because what matters is
    what the install can load, symlinks, ``extra_model_paths.yaml`` and all.

    Both the option as listed and its basename are in the set: an entry is a
    path relative to one of ComfyUI's model folders (``sdxl/base.safetensors``),
    and a caller holding a registered folder's relpath has no way to know which
    prefix that ComfyUI puts in front of it.

    Args:
        object_info: The map from :func:`fetch_object_info`.

    Returns:
        The normalized names, empty for a map that advertises no loader.
    """
    names: set[str] = set()
    for class_type, spec in (object_info or {}).items():
        for field in model_filename_fields(class_type):
            for option in _combo_options(spec, field) or ():
                normalized = _normalize_filename(option)
                names.add(normalized)
                names.add(normalized.rsplit("/", 1)[-1])
    return names


def detect_model_targets(prompt_graph: dict, object_info: dict) -> list[dict]:
    """Every model-loader field naming a file this ComfyUI does not advertise.

    The detect half of the detect-then-patch pair
    :func:`detect_seed_targets`/:func:`apply_seeds` and
    :func:`detect_lora_targets`/:func:`apply_adapter` already are (#1439); the
    patch half is :func:`apply_model_swap`.

    It is :func:`preflight_prompt`'s ``missing_models`` and nothing else, which
    is the point rather than laziness: the swap has to be aimed at exactly the
    fields the pre-flight would report, or it would either patch a field ComfyUI
    was perfectly happy with or leave one it will refuse.

    Args:
        prompt_graph: The API-format graph.
        object_info: The map from :func:`fetch_object_info`.

    Returns:
        ``{node_id, class_type, field, value, note}`` per unloadable field.
    """
    return preflight_prompt(prompt_graph, object_info)["missing_models"]


def apply_model_swap(
    prompt_graph: dict,
    targets: list[dict],
    aliases: dict[str, list[str]],
    object_info: dict,
) -> list[dict]:
    """Point each target at another name for the same model, where one loads.

    The patch half of :func:`detect_model_targets`. *aliases* maps a normalized
    basename to the other names the shelf knows the **same** model by - another
    copy of the identical bytes, which is what makes this a substitution and not
    a suggestion (a same-weights-different-precision file is a different output
    and stays a hint the owner accepts).

    **Every candidate is verified against ``object_info`` before it is written.**
    A swap PixlStash believes in and ComfyUI does not advertise only moves the
    failure from the pre-flight to the queue, so the accepted candidate is one
    this install's own combo list contains - which is also why the aliases may
    be generous: the combo list, not this function, decides.

    The graph is mutated in place, which is what the caller wants for the graph
    it is about to submit; nothing is written back to the stored recipe, whose
    filenames remain the picture's provenance.

    Args:
        prompt_graph: The API-format graph, mutated in place.
        targets: :func:`detect_model_targets`' output.
        aliases: normalized basename -> other names for the same model.
        object_info: The map from :func:`fetch_object_info`.

    Returns:
        One ``{node_id, class_type, field, was, now}`` per field patched, for the
        caller to report and log. A run that quietly loaded a different file
        makes its own lineage a lie, so this list is the whole point of the
        return value.
    """
    substitutions: list[dict] = []
    for target in targets or []:
        node = (prompt_graph or {}).get(str(target.get("node_id")))
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        field = str(target.get("field") or "")
        value = target.get("value")
        if not isinstance(inputs, dict) or not field or not isinstance(value, str):
            continue
        options = _combo_options(object_info.get(node.get("class_type")), field)
        if not options:
            continue
        # The key function `model_name_aliases` uses, which LOWERCASES: the
        # graph's own spelling finds nothing for any name with a capital in it.
        candidates = aliases.get(normalized_filename(value)) or ()
        for candidate in candidates:
            # The OPTION, not the candidate: `_match_option` accepts a candidate
            # whose separators merely normalize onto an advertised entry, and
            # ComfyUI compares exactly - so writing the candidate's own spelling
            # could put `sub\x.safetensors` into a graph on an install that
            # advertises `sub/x.safetensors`, which is the one thing this
            # function's contract promises cannot happen.
            listed = _matching_option(candidate, options)
            if listed is None:
                continue
            inputs[field] = listed
            substitutions.append(
                {
                    "node_id": str(target.get("node_id")),
                    "class_type": node.get("class_type"),
                    "field": field,
                    "was": value,
                    "now": listed,
                }
            )
            break
    return substitutions


def _swap_key(value: str, swaps: dict[str, str]) -> str | None:
    """The key of *swaps* one loader value names, or ``None``.

    The whole recorded name only, separators unified and case folded. There is
    no basename tier: the clone dialog sends the graph's own values as keys, so
    an exact match always exists, and a basename one would let a swap of
    ``diffusion_pytorch_model.safetensors`` rewrite a ControlNet loader's
    ``canny/diffusion_pytorch_model.safetensors`` too. Two keys folding onto
    one value is no answer: which of them was meant is a guess.
    """
    wanted = _normalize_filename(value).lower()
    hits = [was for was in swaps if _normalize_filename(was).lower() == wanted]
    return hits[0] if len(hits) == 1 else None


def _option_by_basename(value: str, options: list[str]) -> str | None:
    """The one option whose basename is *value*'s, in ComfyUI's spelling.

    A shelf row knows its file by name, and ComfyUI lists it under whatever
    subfolder of its model folder it sits in (``flux/krea2.safetensors``), so a
    whole-name match alone would refuse nearly every real swap. Two options of
    that basename is not an answer. Case is kept, as in :func:`_matching_option`.
    """
    hits = _options_by_basename(value, options)
    return hits[0] if len(hits) == 1 else None


def _options_by_basename(value: str, options: list[str]) -> list[str]:
    """Every option whose basename is *value*'s, in ComfyUI's spelling."""
    base = _normalize_filename(value).rsplit("/", 1)[-1]
    return [
        option
        for option in options
        if _normalize_filename(option).rsplit("/", 1)[-1] == base
    ]


def listed_as(filename: str, options: list[str]) -> str | None:
    """How a loader lists *filename*, or ``None`` when it does not.

    The rule :func:`apply_filename_swap` writes a replacement by: the exact
    option, else the one option of that basename. Shared so a file offered as
    a replacement is one the rewrite will then load.
    """
    return _matching_option(filename, options) or _option_by_basename(filename, options)


def apply_filename_swap(
    prompt_graph: dict,
    swaps: dict[str, str],
    object_info: dict | None = None,
    fields: Callable[[str, str], bool] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Point every loader naming one file at another file instead.

    The clone-with-new-models rewrite. Deliberately not :func:`apply_model_swap`:
    that one substitutes **the same bytes** under another name, aimed at fields
    ComfyUI cannot load; this one replaces a file that loads perfectly well with
    a **different** file the owner chose. Same shape, opposite intent.

    Swapped by filename, never by node address: every loader field naming a
    *swaps* key is rewritten, wherever it is in the graph. The fields read come
    from :func:`pixlstash.utils.comfyui_utilities.iter_model_fields_api`, the
    walk the clone dialog's slot list reads too, so the two agree on which
    widgets name a model.

    With *object_info* the replacement is written in **the option's spelling**
    (:func:`_matching_option`, then :func:`_option_by_basename`), because
    ComfyUI compares exactly; a replacement
    that loader does not advertise is left unwritten and reported. Without it
    the replacement is written as given and marked ``verified: False``: the
    clone must not need ComfyUI to be running.

    Args:
        prompt_graph: The API-format graph, mutated in place.
        swaps: The graph's filename -> the filename to load instead.
        object_info: The map from :func:`fetch_object_info`, or ``None``.
        fields: Only rewrite the fields for which ``fields(class_type,
            field)`` is true, or every model field when ``None``. A
            workflow's model fix names one kind of model, and a field of
            another kind holding a file of the same name is no place for it.

    Returns:
        ``(substitutions, unswapped)``. One ``{node_id, class_type, field, was,
        now, verified}`` per field rewritten, and one ``{was, now, reason}`` per
        swap that did not land: ``not_in_graph`` when no field names it,
        ``not_on_comfyui`` when ComfyUI does not list the replacement, and
        ``several_on_comfyui`` when it lists that name in more than one folder.
    """
    # Local for the cycle: `comfyui_utilities` imports `model_filename_fields`
    # from this module.
    from pixlstash.utils.comfyui_utilities import iter_model_fields_api

    substitutions: list[dict] = []
    unswapped: list[dict] = []
    matched: set[str] = set()
    # Listed first, then written: the walk reads the inputs it rewrites.
    for node_id, class_type, field, value in list(iter_model_fields_api(prompt_graph)):
        if fields is not None and not fields(class_type, field):
            continue
        key = _swap_key(value, swaps)
        if key is None:
            continue
        matched.add(key)
        now = swaps[key]
        verified = False
        options = (
            _combo_options(object_info.get(class_type), field)
            if object_info is not None
            else None
        )
        if options:
            listed = listed_as(now, options)
            if listed is None:
                # Two files of that name in two folders may be two different
                # models: writing either is a guess, so it is refused - but as
                # what it is, not as a file ComfyUI does not have.
                several = len(_options_by_basename(now, options)) > 1
                unswapped.append(
                    {
                        "was": value,
                        "now": now,
                        "reason": "several_on_comfyui" if several else "not_on_comfyui",
                    }
                )
                continue
            now, verified = listed, True
        if now == value:
            # The owner kept this file: nothing to write or report.
            continue
        prompt_graph[node_id]["inputs"][field] = now
        substitutions.append(
            {
                "node_id": str(node_id),
                "class_type": class_type,
                "field": field,
                "was": value,
                "now": now,
                "verified": verified,
            }
        )
    unswapped.extend(
        {"was": was, "now": now, "reason": "not_in_graph"}
        for was, now in swaps.items()
        if was not in matched
    )
    return substitutions, unswapped


def plan_loader_rewrites(
    prompt_graph: dict, swaps: dict[str, str], object_info: dict | None = None
) -> list[dict]:
    """The loaders a filename swap needs another node class for.

    A core loader cannot read a GGUF file and the GGUF pack's UNET loader reads
    nothing else, so a swap across that line swaps the node too: ``UNETLoader``
    to ``UnetLoaderGGUF`` and back, the CLIP loaders one way. Decided by file
    type, never by what ComfyUI lists, so the plan is the same with ComfyUI
    down; *object_info* only says whether the new class is installed.

    ponytail: GGUF is the one pack known here. Another pack's loader (NF4,
    MultiGPU) keeps its class, and a file it cannot read is then refused by
    :func:`apply_filename_swap` as not listed.

    Returns:
        One ``{node_id, was, now, pack, installed}`` per node to rewrite:
        ``pack`` names the node pack ``now`` comes from (``None`` for core
        ComfyUI), ``installed`` is ``None`` when ComfyUI was not asked.
    """
    # Local for the cycle, as in apply_filename_swap.
    from pixlstash.utils.comfyui_utilities import iter_model_fields_api

    new_files: dict[str, list[str]] = {}
    for node_id, _class_type, _field, value in iter_model_fields_api(prompt_graph):
        key = _swap_key(value, swaps)
        if key is not None:
            new_files.setdefault(node_id, []).append(swaps[key])
    rewrites = []
    for node_id, files in new_files.items():
        class_type = prompt_graph[node_id].get("class_type", "")
        gguf = any(name.lower().endswith(".gguf") for name in files)
        if gguf and class_type in _GGUF_LOADERS:
            now, pack = _GGUF_LOADERS[class_type][0], GGUF_PACK
        elif not gguf and class_type in _GGUF_UNET_LOADERS:
            now, pack = "UNETLoader", None
        else:
            continue
        rewrites.append(
            {
                # The graph's own key, so the rewrite can index it whatever
                # its type; a JSON graph's keys are strings anyway.
                "node_id": node_id,
                "was": class_type,
                "now": now,
                "pack": pack,
                "installed": None if object_info is None else now in object_info,
            }
        )
    return rewrites


def apply_loader_rewrites(prompt_graph: dict, rewrites: list[dict]) -> None:
    """Give each node of *rewrites* its new class, in place.

    The file fields and the links stay as they are (the counterparts share
    them); an input only the core loader takes is dropped on the way to GGUF
    and set to its default on the way back.
    """
    for rewrite in rewrites:
        node = prompt_graph[rewrite["node_id"]]
        inputs = node.setdefault("inputs", {})
        if rewrite["was"] in _GGUF_LOADERS:
            for field in _GGUF_LOADERS[rewrite["was"]][1]:
                inputs.pop(field, None)
        else:
            for field, value in _GGUF_LOADERS[rewrite["now"]][1].items():
                inputs.setdefault(field, value)
        node["class_type"] = rewrite["now"]


# The CLIP loader `type` a base model family's text encoder loads as, in
# ComfyUI's spelling. A family missing here keeps the graph's own type; a type
# a loader class does not list (`flux` on a single CLIPLoader) is skipped.
CLIP_TYPE_BY_FAMILY = {
    "chroma": "chroma",
    "flux1": "flux",
    "flux2": "flux2",
    "hidream": "hidream",
    "hunyuan_image": "hunyuan_image",
    "krea2": "krea2",
    "ltxv": "ltxv",
    "lumina": "lumina2",
    "moss_image": "moss_image",
    "pixart": "pixart",
    "qwen": "qwen_image",
    "sd35": "sd3",
    "wan": "wan",
    "zimage": "lumina2",
}
# The inputs a prompt reaches a sampler or guider through, and the ones a CLIP
# reaches its encode node through. Never the picture or latent stream, which
# crosses from one model's branch into another's in a two-model graph.
_CONDITIONING_INPUTS = ("positive", "negative", "conditioning")


def swap_target(value: str, swaps: dict[str, str]) -> str | None:
    """The file *swaps* puts where a loader names *value*, or ``None``.

    By :func:`apply_filename_swap`'s own matching, so a caller reading which
    file a swap loads agrees with the rewrite on every spelling.
    """
    key = _swap_key(value, swaps)
    return swaps[key] if key is not None else None


def _model_root(graph: dict, link) -> str | None:
    """The node a ``model`` link's chain starts at: its loader."""
    seen: set[str] = set()
    while is_link(link) and str(link[0]) not in seen:
        node_id = str(link[0])
        seen.add(node_id)
        node = graph.get(node_id) or graph.get(link[0])
        if not isinstance(node, dict):
            return None
        upstream = (node.get("inputs") or {}).get("model")
        if not is_link(upstream):
            return node_id
        link = upstream
    return None


def _prompt_encoders(graph: dict, link) -> set[str]:
    """Every CLIP loader whose prompt feeds a conditioning *link*."""
    found: set[str] = set()
    stack = [link]
    seen: set[str] = set()
    while stack:
        current = stack.pop()
        if not is_link(current) or str(current[0]) in seen:
            continue
        node_id = str(current[0])
        seen.add(node_id)
        node = graph.get(node_id) or graph.get(current[0])
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs") or {}
        if isinstance(inputs.get("type"), str) and any(
            f.startswith("clip_name")
            for f in model_filename_fields(node.get("class_type", ""))
        ):
            found.add(node_id)
            continue
        stack.extend(
            value
            for name, value in inputs.items()
            if name == "clip" or name.startswith(_CONDITIONING_INPUTS)
        )
    return found


def retype_text_encoders(
    prompt_graph: dict, families: dict[str, str], object_info: dict | None = None
) -> list[dict]:
    """Give each CLIP loader the ``type`` its replaced base model loads as.

    A clone onto another base model swaps the files but the loader's ``type``
    still names the old model, and ComfyUI then encodes the prompt for it
    (a Krea 2 clone of a Qwen-Image graph fails in the sampler). An encoder
    belongs to the base loaders whose sampler or guider its prompt meets (the
    ``model`` input's chain beside a conditioning input's), so a two-model
    graph retypes only the replaced model's encoder. One that meets no
    replaced loader, or loaders of two families, keeps its type; so does one
    whose new ``type`` ComfyUI does not list for its class.

    Args:
        families: A replaced base loader's node id -> the family of the file
            it now loads.

    Returns:
        One ``{node_id, class_type, was, now}`` per loader rewritten.
    """
    owners: dict[str, set[str]] = {}
    for node in prompt_graph.values():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if not isinstance(inputs, dict) or not is_link(inputs.get("model")):
            continue
        root = _model_root(prompt_graph, inputs["model"])
        if root is None:
            continue
        for name, value in inputs.items():
            if name.startswith(_CONDITIONING_INPUTS):
                for encoder in _prompt_encoders(prompt_graph, value):
                    owners.setdefault(encoder, set()).add(root)
    rewritten = []
    for node_id, roots in owners.items():
        node = prompt_graph.get(node_id)
        if node is None:
            continue
        family = {families.get(root) for root in roots}
        now = CLIP_TYPE_BY_FAMILY.get(family.pop() or "") if len(family) == 1 else None
        class_type = node.get("class_type", "")
        inputs = node["inputs"]
        was = inputs["type"]
        if now is None or was == now:
            continue
        options = listed_options(object_info, class_type, "type")
        if options and now not in options:
            logger.warning(
                "Clone keeps CLIP type %r on node %s (%s): ComfyUI does not list "
                "%r for it, so the text encoder may load for the old model",
                was,
                node_id,
                class_type,
                now,
            )
            continue
        inputs["type"] = now
        rewritten.append(
            {"node_id": node_id, "class_type": class_type, "was": was, "now": now}
        )
    return rewritten


def detect_seed_targets(prompt_graph: dict, object_info: dict) -> list[dict]:
    """Find every patchable seed input in *prompt_graph*.

    A class allowlist cannot converge on arbitrary user graphs, so this asks
    ComfyUI instead: **an input is a seed when its declared type is ``INT`` and
    its options carry a truthy ``control_after_generate``** - the flag ComfyUI
    sets on exactly the inputs its own frontend re-rolls between runs. That
    covers core samplers and every custom node pack for free, with no list to
    maintain. Both serialisations count: legacy nodes emit ``true``, V3-schema
    nodes emit the string ``"fixed"`` / ``"randomize"``, so truthiness is the
    test, not identity. Most packs (Impact's ``FaceDetailer``, rgthree's
    ``Seed``) declare no flag, and the frontend then goes by the input's name
    (:func:`control_by_name`), so this does too.

    :data:`SEED_PASSTHROUGH_CLASSES` are the exception and are reached **only**
    by following a link from a real seed consumer. ``PrimitiveInt`` carries
    ``control_after_generate`` unconditionally, including when it is driving
    width or height - scanning it directly would randomize the image
    dimensions, which the shipped ``FLUX.2 Klein 9B T2I`` template would hit.

    Args:
        prompt_graph: The API-format graph.
        object_info: The map from :func:`fetch_object_info`.

    Returns:
        ``[{"node_id", "class_type", "field", "value", "max"}, …]``, deduped.
    """
    targets: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def _visit(node_id: str, depth: int = 0) -> None:
        if depth > _MAX_SEED_LINK_DEPTH:
            return
        node = (prompt_graph or {}).get(node_id)
        if not isinstance(node, dict):
            return
        class_type = node.get("class_type")
        spec = object_info.get(class_type)
        inputs = node.get("inputs")
        if not isinstance(inputs, dict) or not isinstance(spec, dict):
            return
        for field, value in inputs.items():
            found = find_input_spec(spec, field)
            if found is None:
                continue
            type_field, opts = found
            if type_field != "INT":
                continue
            if not opts.get("control_after_generate") and not control_by_name(
                field, type_field, opts
            ):
                continue
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                key = (str(node_id), field)
                if key in seen:
                    continue
                seen.add(key)
                targets.append(
                    {
                        "node_id": str(node_id),
                        "class_type": class_type,
                        "field": field,
                        "value": int(value),
                        "max": int(opts.get("max") or MAX_SEED_64),
                    }
                )
            elif isinstance(value, (list, tuple)) and len(value) == 2:
                # The seed is wired in from a passthrough primitive; patch that.
                ref_id = str(value[0])
                ref = (prompt_graph or {}).get(ref_id)
                if isinstance(ref, dict) and ref.get("class_type") in (
                    SEED_PASSTHROUGH_CLASSES
                ):
                    _visit(ref_id, depth + 1)

    for node_id in list((prompt_graph or {}).keys()):
        node = prompt_graph[node_id]
        if not isinstance(node, dict):
            continue
        if node.get("class_type") in SEED_PASSTHROUGH_CLASSES:
            # Only reachable via a link from a real consumer - see the docstring.
            continue
        _visit(str(node_id))

    return targets


def apply_seeds(prompt_graph: dict, targets: list[dict], seed: int | None) -> int:
    """Write *seed* (or a fresh random value) into every detected seed target.

    Args:
        prompt_graph: The graph to mutate in place.
        targets: The output of :func:`detect_seed_targets`.
        seed: The value to pin, or ``None`` to draw a fresh random one per
            target, clamped to that target's declared maximum.

    Returns:
        How many inputs were written.
    """
    written = 0
    for target in targets or []:
        node = (prompt_graph or {}).get(target.get("node_id"))
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        ceiling = int(target.get("max") or MAX_SEED_64)
        value = random.randint(0, min(ceiling, MAX_SEED_64)) if seed is None else seed
        inputs[target["field"]] = min(value, ceiling)
        written += 1
    return written


def detect_lora_targets(prompt_graph: dict, *, with_off: bool = False) -> list[dict]:
    """Find every LoRA slot in *prompt_graph* a shelf adapter can be put into.

    By **field name**, not by class: every pack that wraps ComfyUI's own LoRA
    loader keeps its ``lora_name`` widget (``LoraLoaderModelOnly``,
    ``LoraLoaderGGUF``, the ``LoRALoader`` spelling, and the third-party ones
    that copy it), so a class allowlist would have to grow for each and would
    quietly refuse the rest. The same reasoning as :func:`detect_seed_targets`,
    one step cheaper: no ``object_info`` is needed, because the field's name is
    the whole rule. A stacker's numbered widgets (``lora_name_1``,
    ``lora_name_2``) count too, each as its own slot, and so do the rows of
    ComfyUI's own stack loaders (``loras.0.lora_name``). A row that is switched
    off is left out: ComfyUI skips it, so it holds no LoRA the graph uses.
    *with_off* lists it too, for a caller that asks what the graph names.

    **The known reach is a stacker that does not name its slots that way**:
    rgthree's Power Lora Loader holds them as dicts under ``lora_1``, so this
    finds nothing there and the caller reports the workflow as having no LoRA
    loader. Reading a widget whose shape is one pack's own is what #1376 has to
    decide, along with inserting a loader where there is none.

    Two kinds of slot, and a graph can hold both:

    - ``by: "filename"`` - a core loader naming a file. What goes in is a name
      the target ComfyUI lists, which :func:`apply_adapter` resolves.
    - ``by: "digest"`` - a ComfyUI-PixlStash loader naming the file by its
      SHA-256 (``adapter_sha256``). The shelf's digest goes in as it is; that
      node resolves or fetches the file itself.

    A slot wired from another node (``[node_id, slot]``) is skipped: it is
    computed at run time and overwriting it would drop the link.

    Args:
        prompt_graph: The API-format graph.

    Returns:
        ``[{"node_id", "class_type", "field", "value", "by", "strengths"}, …]``,
        ``strengths`` being :func:`lora_strengths` for that slot.
    """
    targets: list[dict] = []
    for node_id, node in (prompt_graph or {}).items():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        fields = [
            f
            for f in inputs
            if LORA_FILENAME_FIELD_RE.match(str(f))
            and (with_off or not lora_row_is_off(inputs, f))
        ]
        # One digest slot per spelling-free row: the pack has called the
        # first widget both things, and a node carrying two names is still
        # one adapter to load.
        digest = next((f for f in LORA_DIGEST_FIELDS if f in inputs), None)
        digests = [] if digest is None else [digest]
        # A numbered digest field is a row of its own, as a stacker's
        # `lora_name_2` is: the multi-adapter loader holds one adapter per row.
        digests += [f for f in inputs if _NUMBERED_DIGEST_FIELD_RE.match(str(f))]
        for field in fields + digests:
            value = inputs.get(field)
            if not isinstance(value, str):
                continue
            targets.append(
                {
                    "node_id": str(node_id),
                    "class_type": node.get("class_type"),
                    "field": field,
                    "value": value,
                    "by": "digest" if field in digests else "filename",
                    "strengths": lora_strengths(inputs, field),
                }
            )
    return targets


def lora_row_field(field: str, name: str) -> str:
    """The widget *name* of the row that the LoRA slot *field* stands in.

    A stacker numbers the widgets of one row alike (``lora_name_2`` and
    ``strength_model_2``, ``adapter_sha256_2`` and the same). ComfyUI's stack
    loaders put the row in front (``loras.1.lora_name`` and
    ``loras.1.strength``).
    """
    group, dot, slot = field.rpartition(".")
    number = re.search(r"_\d+$", slot)
    return f"{group}{dot}{name}{number.group(0) if number else ''}"


def lora_row_is_off(inputs: dict, field: str) -> bool:
    """Whether *field* names a LoRA in a row that ComfyUI skips.

    Only the rows of ComfyUI's stack loaders have such a switch.
    """
    return "." in field and inputs.get(lora_row_field(field, "enabled")) is False


def drop_lora_row(inputs: dict, field: str) -> None:
    """Take the row of the LoRA slot *field* out of a stack loader's *inputs*.

    The rows after it move up, as they do when the row is removed in ComfyUI.
    """
    group, number, _slot = field.split(".")
    moved = {}
    for name in list(inputs):
        row = re.fullmatch(rf"{re.escape(group)}\.(\d+)\.(.+)", name)
        if row is not None and int(row.group(1)) >= int(number):
            value = inputs.pop(name)
            if int(row.group(1)) > int(number):
                moved[f"{group}.{int(row.group(1)) - 1}.{row.group(2)}"] = value
    inputs.update(moved)
    if isinstance(inputs.get(group), int):
        inputs[group] -= 1


def lora_strengths(inputs: dict, field: str) -> dict:
    """The strengths applied beside the LoRA slot named by *field*.

    A stacker that numbers its widgets in step - ``lora_name_2`` weighted by
    ``strength_model_2`` - has each slot's strengths picked out by that slot's
    own suffix rather than the node's first pair. **A pack that numbers them
    some other way** (``model_weight_2``, ``lora_wt_2``) reports the slot with
    no strengths, the same honest empty answer a wired one gets; the rule here
    is the core loader's spelling, as the slot rule above is. A wired strength is computed at run time and has no
    value to report, so it is left out rather than reported as its link.

    A slot with one ``strength`` reports it as ``model``, also where it is the
    text encoder's: it is the only number that slot has.

    Returns:
        ``{"model": float, "clip": float}``, either key absent when the node
        does not carry it.
    """
    strengths: dict[str, float] = {}
    for key, widget in _LORA_STRENGTH_FIELDS:
        value = inputs.get(lora_row_field(field, widget))
        if value is None and key == "model":
            value = inputs.get(lora_row_field(field, "strength"))
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        # A non-finite strength is refused rather than reported: the graph is
        # attacker-authorable file metadata, `json.loads` accepts the `NaN` and
        # `Infinity` literals, and every route that hands these dicts back
        # renders with `allow_nan=False` - so reporting one is a 500 on a read
        # a share-token holder can make.
        if math.isfinite(value):
            strengths[key] = float(value)
    return strengths


class AdapterNotThere(LookupError):
    """The LoRA is on the shelf, and the ComfyUI asked neither lists it nor has
    the ComfyUI-PixlStash loader that would fetch it."""


def _shelf_name_in(filenames: list[str], options: list[str]) -> str | None:
    """Return the option naming one of *filenames*, or ``None`` for no match.

    ComfyUI lists a LoRA as its path relative to that install's ``loras``
    folder; the shelf knows the file's own name and its path relative to the
    folder PixlStash scanned. Those agree only when both sides use the same
    tree, so the names are compared on the basename too, which is what actually
    identifies the file. An exact match wins; a basename that names **several**
    of ComfyUI's files is refused rather than guessed at, because picking one of
    two ``style.safetensors`` is picking the wrong one half the time.

    **This is a match by name, not by content**, and it cannot be anything else:
    ``object_info`` lists names and no digests, so a file of that name on that
    machine is all ComfyUI can be asked for. The digest slot of a
    ComfyUI-PixlStash loader is the exact one, because that node asks PixlStash.

    Raises:
        LookupError: When the basename matches more than one of *options*.
    """
    by_path = {_normalize_filename(opt): opt for opt in options}
    by_base: dict[str, set[str]] = {}
    for normalized, option in by_path.items():
        by_base.setdefault(normalized.rsplit("/", 1)[-1].lower(), set()).add(option)
    candidates = [_normalize_filename(name) for name in filenames if name]
    for name in candidates:
        if name in by_path:
            return by_path[name]
    for name in candidates:
        matched = by_base.get(name.rsplit("/", 1)[-1].lower())
        if not matched:
            continue
        if len(matched) > 1:
            raise LookupError(
                f"{name.rsplit('/', 1)[-1]} names {len(matched)} different files "
                "in this ComfyUI, so PixlStash cannot tell which one you mean."
            )
        return next(iter(matched))
    return None


def apply_adapter(
    prompt_graph: dict, targets: list[dict], adapter: dict, object_info: dict | None
) -> int:
    """Put one shelf adapter into every LoRA slot of *prompt_graph*.

    Each slot is written the way its own loader reads it (the decision on
    #1310): a core loader gets a filename this ComfyUI lists, a
    ComfyUI-PixlStash loader gets the digest. No node is substituted and none is
    added, so this works on any ComfyUI and leaves a graph it cannot serve
    alone - see the refusal below.

    Args:
        prompt_graph: The graph to mutate in place.
        targets: The output of :func:`detect_lora_targets`.
        adapter: ``{"sha256": str, "filenames": [str, …]}`` - the shelf model's
            digest and the names it is known by (its own filename and each
            copy's path relative to the folder holding it).
        object_info: The map from :func:`fetch_object_info`, for resolving a
            filename slot against what this ComfyUI actually has. ``None`` is
            a graph stored rather than run (an extract): a filename slot keeps
            its name when that already names the file, else takes the shelf's
            first name for it, and a run of the stored graph resolves it
            against its own ComfyUI.

    Returns:
        How many slots were written.

    Raises:
        LookupError: When a filename slot cannot be resolved - the adapter's
            file is not on that ComfyUI, its name is ambiguous there, or the
            loader does not enumerate its files. Refusing is the point: a name
            ComfyUI does not have comes back as an opaque 400 from ``/prompt``
            after the run has been queued. With no *object_info*, when the
            shelf has no name for the file at all.
    """
    written = 0
    for target in targets or []:
        node = (prompt_graph or {}).get(target.get("node_id"))
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        if target.get("by") == "digest":
            inputs[target["field"]] = adapter["sha256"]
            written += 1
            continue
        if object_info is None:
            filenames = adapter.get("filenames") or []
            if not filenames:
                raise LookupError("That LoRA has no file name on the shelf.")
            # A slot already naming this file keeps the spelling it has.
            current = inputs.get(target["field"])
            kept = isinstance(current, str) and _shelf_name_in(filenames, [current])
            inputs[target["field"]] = kept or filenames[0]
            written += 1
            continue
        class_type = target.get("class_type")
        if class_type not in object_info:
            # Named as the missing node pack it is. The pre-flight would say
            # the same, but the swap is resolved first, and "does not say which
            # files it can load" sends the owner looking in the wrong place.
            raise LookupError(
                f"This ComfyUI has no {class_type} node, which node "
                f"{target['node_id']} needs to load a LoRA."
            )
        options = _combo_options(object_info.get(class_type), target["field"])
        if options is None:
            raise LookupError(
                f"This ComfyUI does not say which LoRA files {class_type} "
                f"(node {target['node_id']}) can load, so PixlStash will not "
                "guess at a name for it."
            )
        name = _shelf_name_in(adapter.get("filenames") or [], options)
        if name is None:
            raise LookupError(
                "That LoRA is on your shelf but not in the ComfyUI this would "
                f"run on, under any name node {target['node_id']} lists."
            )
        inputs[target["field"]] = name
        written += 1
    return written


def _live_graph(graph: dict, object_info: dict) -> dict:
    """*graph* without the nodes no output reads, as ComfyUI runs it.

    ComfyUI executes backwards from its output nodes (``output_node`` in
    ``object_info``: SaveImage, PreviewImage), so a leftover branch - a second
    UNET loader and a LoRA wired into nothing - never runs, and must not be
    read as a second model or a second chain. A graph whose ``object_info``
    names no output node is returned whole: nothing says what is dead.
    """
    live = live_node_ids(graph, object_info)
    if live is None:
        return graph
    dead = sorted(set(map(str, graph)) - live)
    if dead:
        logger.info("Nodes %s feed no output, so the LoRA chain ignores them.", dead)
    return {node_id: node for node_id, node in graph.items() if str(node_id) in live}


def live_lora_targets(prompt_graph: dict, object_info: dict | None) -> list[dict]:
    """:func:`detect_lora_targets` without the loaders no output reads.

    A run matching a recipe's LoRAs to slots must not fill a leftover loader
    wired into nothing (a clone keeps the old model's dead branch): ComfyUI
    never runs it, so the LoRA would be reported placed and do nothing. Every
    slot when ComfyUI did not answer or names no output node, as
    :func:`_live_graph` reads it.
    """
    targets = detect_lora_targets(prompt_graph)
    live = live_node_ids(prompt_graph or {}, object_info) if object_info else None
    if live is None:
        return targets
    return [target for target in targets if str(target["node_id"]) in live]


def _output_ids(graph: dict, object_info: dict) -> list[str]:
    """The ids of *graph*'s output nodes, as ``object_info`` marks them."""
    return [
        str(node_id)
        for node_id, node in graph.items()
        if isinstance(node, dict)
        and (object_info.get(node.get("class_type")) or {}).get("output_node")
    ]


def live_node_ids(graph: dict, object_info: dict) -> set[str] | None:
    """The ids of the nodes some output reads, or ``None`` when none is known.

    ``None`` rather than every id: a graph whose ``object_info`` names no
    output node says nothing about which of its nodes are dead.
    """
    outputs = _output_ids(graph, object_info)
    if not outputs:
        return None
    live: set[str] = set()
    pending = list(outputs)
    while pending:
        node_id = pending.pop()
        if node_id in live or not isinstance(graph.get(node_id), dict):
            continue
        live.add(node_id)
        pending.extend(
            str(value[0])
            for value in (graph[node_id].get("inputs") or {}).values()
            if is_link(value)
        )
    return live


def _model_links(graph: dict, object_info: dict) -> list[dict]:
    """Every link in *graph* carrying a model or a CLIP, typed by its source.

    The type is read off the SOURCE's ``object_info`` output list, never off
    the consumer's input name: an API-format link is ``[node_id, index]`` with
    no type on it, and ``ModelMergeSimple`` reads its models as ``model1`` and
    ``model2``. Shared by the insertion planner and the chain reader, which
    must agree on what reads the model.

    Returns:
        ``[{"node_id", "class_type", "field", "type", "source", "kind"}, …]``,
        ``type`` being ``MODEL`` or ``CLIP``, ``source`` ``(node_id, index)``.
        A link carrying any other kind of model (an upscaler's, a detector's)
        is left out: no LoRA loader goes on its path.

    **A source ComfyUI cannot type is typed by its reader instead.** A seed
    node from a pack this ComfyUI lacks hands the sampler an INT, and the
    sampler's own spec says ``seed`` is an INT: that link is no model, and the
    single MODEL path from checkpoint to sampler is still there to follow. Only
    when neither end says what the link carries is it refused.

    Raises:
        LookupError: A link neither end can type - a source class this ComfyUI
            lacks (or whose output list does not reach the link's index) read
            by an input whose type is unknown too - since it may be the model.
    """
    links: list[dict] = []
    for node_id, node in graph.items():
        if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
            continue
        for field, value in node["inputs"].items():
            if not is_link(value) or not isinstance(graph.get(value[0]), dict):
                continue
            source_class = graph[value[0]].get("class_type")
            spec = object_info.get(source_class)
            outputs = spec.get("output") if isinstance(spec, dict) else None
            if isinstance(outputs, list) and 0 <= value[1] <= len(outputs) - 1:
                kind = outputs[value[1]]
            else:
                # Not a type PixlStash can read off the source: no such class,
                # no output list, or one shorter than the graph's own link. The
                # reader's declared input type answers instead; with neither,
                # the link may be the model itself.
                kind = _declared_input_type(
                    object_info.get(node.get("class_type")), field
                )
                if kind is None:
                    what = (
                        f"This ComfyUI has no {source_class} node"
                        if not isinstance(spec, dict)
                        else f"This ComfyUI does not say what {source_class} hands on"
                    )
                    raise LookupError(
                        f"{what}, and #{node_id} {node.get('class_type')} does not "
                        f"say what its {field} takes, so PixlStash cannot tell "
                        f"whether node {value[0]} hands on the model."
                    )
                logger.info(
                    "Node %s (%s) cannot be typed by this ComfyUI; its link into "
                    "#%s %s is read as %s, the type that input declares.",
                    value[0],
                    source_class,
                    node_id,
                    field,
                    kind,
                )
            # Only the two types a LoRA loader patches. Any other "model"
            # (UPSCALE_MODEL, a detector, WANVIDEOMODEL) is on a path of its
            # own, and the MODEL path from source to sampler is the only one a
            # loader goes in.
            if kind in ("MODEL", "CLIP"):
                links.append(
                    {
                        "node_id": str(node_id),
                        "class_type": node.get("class_type"),
                        "field": field,
                        "type": kind,
                        "source": (value[0], value[1]),
                    }
                )
    return _without_prompt_free_clips(graph, links, object_info)


def _without_prompt_free_clips(
    graph: dict, links: list[dict], object_info: dict
) -> list[dict]:
    """*links* without the CLIP chains that condition nothing.

    A language model loaded as a CLIP to rewrite the prompt (Qwen-Image-2.1's
    prompt enhancer, read by ``TextGenerate``) hands on text, not
    conditioning: no LoRA is for it, and counting it as a second text encoder
    refused every graph carrying one. A chain that reaches a node ComfyUI
    cannot type is kept, since that node may be the encoder.
    """
    readers: dict[str, list[str]] = {}
    for link in links:
        if link["type"] == "CLIP":
            readers.setdefault(str(link["source"][0]), []).append(link["node_id"])
    dropped: set[str] = set()
    for root, _ in _sources(links, "CLIP"):
        reached, pending, conditions = {str(root)}, [str(root)], False
        while pending and not conditions:
            for reader in readers.get(pending.pop(), []):
                if reader in reached:
                    continue
                reached.add(reader)
                class_type = (graph.get(reader) or {}).get("class_type")
                outputs = (object_info.get(class_type) or {}).get("output")
                if not isinstance(outputs, list) or "CONDITIONING" in outputs:
                    conditions = True
                    break
                pending.append(reader)
        if not conditions:
            logger.info(
                "Node %s hands its CLIP to no text encoder (only %s), so no LoRA "
                "is for it.",
                root,
                sorted(reached - {str(root)}),
            )
            dropped |= reached
    return [
        link
        for link in links
        if link["type"] != "CLIP" or str(link["source"][0]) not in dropped
    ]


def _declared_input_type(node_spec: dict | None, field: str) -> str | None:
    """The type *node_spec* declares for its input *field*, or ``None``.

    A combo (a list of options) is a value, not a link type, and reads as
    ``"COMBO"``. ``None`` for an unknown class, an undeclared field, or the
    wildcard ``*``, none of which says what the link carries.
    """
    inputs = node_spec.get("input") if isinstance(node_spec, dict) else None
    for group in ("required", "optional"):
        entry = ((inputs or {}).get(group) or {}).get(field)
        if not isinstance(entry, (list, tuple)) or not entry:
            continue
        declared = entry[0]
        if isinstance(declared, list):
            return "COMBO"
        if isinstance(declared, str) and declared and declared != "*":
            return declared
        return None
    return None


def _sources(links: list[dict], kind: str) -> list[tuple]:
    """Every ``(node_id, output)`` handing out *kind* from a node taking none."""
    takers = {link["node_id"] for link in links if link["type"] == kind}
    return sorted(
        {
            link["source"]
            for link in links
            if link["type"] == kind and link["source"][0] not in takers
        }
    )


def _source_of(graph: dict, links: list[dict], kind: str) -> dict | None:
    """The one node handing out *kind* that takes no *kind* itself, or ``None``.

    Raises:
        LookupError: When there are several - a refiner, a merge: which one a
            LoRA is for is the owner's call.
    """
    roots = _sources(links, kind)
    if len(roots) > 1:
        named = ", ".join(f"#{n} {graph[n].get('class_type')}" for n, _ in roots)
        what = "models" if kind == "MODEL" else "text encoders"
        raise LookupError(
            f"This workflow loads {len(roots)} {what} ({named}), so PixlStash "
            "cannot tell which one the LoRA is for. Add the loader in ComfyUI."
        )
    if not roots:
        return None
    node_id, output = roots[0]
    return {
        "node_id": node_id,
        "class_type": graph[node_id].get("class_type"),
        "output": output,
    }


def _same_loader(graph: dict, roots: list[tuple]) -> bool:
    """Whether every source in *roots* is one loader set the same way.

    The same class handing on the same output, holding the same values: the
    same file loaded again, as a graph made of copies of one pipeline does.
    ponytail: the same file, not the same family; two files of one family (a
    finetune per pass) still differ here, and telling them alike needs the
    shelf, which this graph-only planner does not read.
    """
    first_id, first_output = roots[0]
    first = graph[first_id]
    return all(
        output == first_output
        and graph[node_id].get("class_type") == first.get("class_type")
        and graph[node_id].get("inputs") == first.get("inputs")
        for node_id, output in roots
    )


def plan_lora_insertion(prompt_graph: dict, object_info: dict) -> dict:
    """Where a LoRA loader would go in a graph that has none (#1376).

    The loader is spliced in **right after the model source**: every input that
    reads the loaded model's MODEL output reads the loader's instead, and the
    same for CLIP, so the whole chain downstream - model patches, samplers,
    text encoders - keeps working and sees the LoRA. Nothing is written here;
    the plan is what the owner is shown before a run, and what
    :func:`insert_adapter` carries out.

    **Typed by ComfyUI, not by field name.** A link in an API-format graph is
    ``[node_id, output_index]`` with no type, and a consumer's input name is a
    guess (``ModelMergeSimple`` takes ``model1``). ``object_info`` lists every
    class's outputs, so a link's type is exact - and an input the rewiring
    missed would run that branch without the LoRA and say nothing.

    The source is the node handing out MODEL that takes no MODEL itself: a
    checkpoint, a UNET or GGUF loader. CLIP the same way, which may be another
    node (a UNET graph with its own CLIP loader) or none at all (a graph whose
    conditioning does not come from a CLIP), when a model-only loader goes in.

    **A graph that loads the same model several times gets a loader after
    each.** Copies of one pipeline each carry their own loader of the same
    file (:func:`_same_loader`), and a LoRA for that model is for every one
    of them: a loader after only the first would run the rest without it.
    Each takes the CLIP its own node hands out, or else the next CLIP loader
    standing apart, in node order; a model left with none gets a model-only
    loader.

    Returns:
        ``{"model": {"node_id", "class_type", "output"}, "clip": … or None,
        "rewires": [{"node_id", "class_type", "field", "type"}, …],
        "also": [{"model", "clip", "rewires"}, …], "pixlstash_loader": bool}``
        - ``also`` being the same splice after every further copy of the
        model (empty for the usual one), and the last whether the loader that
        resolves by digest could be the one inserted, which is what makes a
        picture from that run unreplayable by "Generate variants".

    **A node that loads a LoRA some way of its own does not stop it.** A
    stacker, a prompt-tag encoder or a character prompt builder is an ordinary
    node here: a loader spliced into the MODEL path patches the model whatever
    that node does, and it applies alongside, never instead.

    Raises:
        LookupError: When the graph cannot be spliced honestly - no model
            source, several that differ (a refiner, a merge: which one the
            LoRA is for is the owner's call), more text encoders than there
            are loaders to take them, a CLIP source that reads the model
            (splicing would make a cycle), or a link neither end can type, so
            what it carries is unknown. Another kind of model (an upscaler's,
            ``WANVIDEOMODEL``) is on a path of its own and changes nothing.
    """
    graph = _live_graph(prompt_graph or {}, object_info)
    links = _model_links(graph, object_info)

    def sources_of(kind: str) -> list[dict]:
        roots = _sources(links, kind)
        if len(roots) < 2 or not _same_loader(graph, roots):
            # One source, none, or several that differ: the refusal is here.
            lone = _source_of(graph, links, kind)
            return [lone] if lone else []
        return sorted(
            (
                {
                    "node_id": node_id,
                    "class_type": graph[node_id].get("class_type"),
                    "output": output,
                }
                for node_id, output in roots
            ),
            key=lambda source: _node_order_key(source["node_id"]),
        )

    models = sources_of("MODEL")
    if not models:
        raise LookupError(
            "PixlStash could not find the model this workflow loads, so there is "
            "nowhere to put a LoRA."
        )
    clips = sources_of("CLIP")
    model_readers = {link["node_id"] for link in links if link["type"] == "MODEL"}
    for clip in clips:
        if clip["node_id"] in model_readers:
            # The loader would feed a node its own CLIP input comes through: a
            # cycle ComfyUI refuses, after the run is queued.
            raise LookupError(
                f"#{clip['node_id']} {clip['class_type']} hands out this "
                "workflow's CLIP and reads its model, so a LoRA loader cannot "
                "sit in front of both. Add the loader in ComfyUI."
            )
    # A loader takes one model and one CLIP. A node handing out both (a
    # checkpoint) keeps its own CLIP; the CLIP loaders that stand apart go to
    # the models that have none, one each.
    # ponytail: paired in node order, which is how copies of one pipeline are
    # numbered; pair by the sampler they meet at if a graph ever interleaves.
    own = {clip["node_id"]: clip for clip in clips}
    model_nodes = {model["node_id"] for model in models}
    apart = [clip for clip in clips if clip["node_id"] not in model_nodes]
    pairs = [
        (model, own.get(model["node_id"]) or (apart.pop(0) if apart else None))
        for model in models
    ]
    if apart or len(own) != len(clips):
        # A text encoder no loader is left for would run without the LoRA.
        named = ", ".join(f"#{c['node_id']} {c['class_type']}" for c in clips)
        raise LookupError(
            f"This workflow loads {len(clips)} text encoders ({named}) for "
            f"{len(models)} {'model' if len(models) == 1 else 'models'}, so "
            "PixlStash cannot tell which one the LoRA is for. Add the loader in "
            "ComfyUI."
        )

    def splice(model: dict, clip: dict | None) -> dict:
        ends = {
            (source["node_id"], source["output"])
            for source in (model, clip)
            if source is not None
        }
        rewires = [
            {key: link[key] for key in ("node_id", "class_type", "field", "type")}
            for link in links
            if link["source"] in ends
        ]
        # Numeric where the id is a number, so the owner-facing sentence reads
        # #3 before #10; a subgraph id ("75:83") keeps its place after them.
        rewires.sort(
            key=lambda r: (r["type"], _node_order_key(r["node_id"]), r["field"])
        )
        return {"model": model, "clip": clip, "rewires": rewires}

    first, *rest = (splice(model, clip) for model, clip in pairs)
    return {
        **first,
        "also": rest,
        # Whether _inserted_loader *could* reach for the digest loader: which
        # one it takes depends on the adapter, which is not chosen yet, and the
        # owner is owed the worse case before they choose.
        "pixlstash_loader": PIXLSTASH_ADAPTER_LOADER in object_info,
    }


def _widget_defaults(node_spec: dict) -> dict:
    """The value every widget of a node would start at in ComfyUI's own editor."""
    values = {}
    inputs = node_spec.get("input") if isinstance(node_spec, dict) else None
    for group in ("required", "optional"):
        for field, entry in ((inputs or {}).get(group) or {}).items():
            if not isinstance(entry, (list, tuple)) or not entry:
                continue
            opts = entry[1] if len(entry) > 1 and isinstance(entry[1], dict) else {}
            if "default" in opts:
                values[field] = opts["default"]
            elif group == "required":
                options = _combo_options(node_spec, field)
                if options:
                    values[field] = options[0]
    return values


def _inserted_loader(
    adapter: dict, object_info: dict, with_clip: bool
) -> tuple[str, str, str]:
    """``(class, field, value)`` of the loader to insert for *adapter*.

    ComfyUI's own loader first, when this ComfyUI lists the file: it needs no
    node pack. The ComfyUI-PixlStash loader when the file is not there by
    name, since it resolves the file by its digest and fetches it when it has
    to.

    Raises:
        LookupError: When neither can load it, saying why the first could not.
    """
    core = "LoraLoader" if with_clip else "LoraLoaderModelOnly"
    refusal, reason = LookupError, f"This ComfyUI has no {core} node"
    if core in object_info:
        options = _combo_options(object_info[core], "lora_name")
        if options is None:
            reason = f"This ComfyUI does not say which LoRA files {core} can load"
        else:
            try:
                name = _shelf_name_in(adapter.get("filenames") or [], options)
            except LookupError as exc:
                logger.info("A LoRA name is ambiguous on this ComfyUI: %s", exc)
                name, reason = None, str(exc).rstrip(".")
            else:
                refusal = AdapterNotThere
                reason = "That LoRA is on your shelf but not in this ComfyUI"
            if name is not None:
                return core, "lora_name", name
    if PIXLSTASH_ADAPTER_LOADER in object_info:
        return PIXLSTASH_ADAPTER_LOADER, "adapter_sha256", adapter["sha256"]
    raise refusal(
        f"{reason}, and ComfyUI-PixlStash, which could fetch it by its hash, is "
        f"not installed there. {PIXLSTASH_PACK_INSTALL_HINT}"
    )


def insert_adapter(
    prompt_graph: dict,
    plan: dict,
    adapter: dict,
    object_info: dict,
) -> dict:
    """Add a LoRA loader carrying *adapter* to *prompt_graph*, as *plan* says.

    The loader is chosen by :func:`_inserted_loader`, starts at its widgets'
    own defaults (strength 1.0), takes the planned sources, and every planned
    input is rewired to it. A plan for a model loaded several times
    (``also``) gets one loader after each. The whole plan is checked against
    the graph first, so a graph that no longer reads what the plan saw is
    refused whole rather than half rewired.

    Args:
        prompt_graph: The graph to mutate in place.
        plan: The output of :func:`plan_lora_insertion` for this graph.
        adapter: ``{"sha256", "filenames"}``, as for :func:`apply_adapter`.
        object_info: The map the plan was made with.

    Returns:
        ``{"node_id", "class_type", "also": [{"node_id", "class_type"}, …]}``:
        the loader added, and the ones added for the plan's ``also``.

    Raises:
        LookupError: When no loader can carry the adapter on this ComfyUI, or
            the graph has diverged from the plan.
    """
    splices = [plan, *(plan.get("also") or [])]
    loaders = [
        _checked_loader(prompt_graph, splice, adapter, object_info)
        for splice in splices
    ]
    first, *rest = (
        _splice_loader(prompt_graph, splice, object_info, *loader)
        for splice, loader in zip(splices, loaders)
    )
    return {**first, "also": rest}


def _checked_loader(
    prompt_graph: dict, splice: dict, adapter: dict, object_info: dict
) -> tuple[str, str, str]:
    """The loader :func:`_inserted_loader` picks for *splice*, once it fits.

    Nothing is changed here: the loader's wiring and every planned input are
    checked, so :func:`insert_adapter` can refuse before its first edit.

    Raises:
        LookupError: When no loader can carry the adapter on this ComfyUI, or
            the graph has diverged from the plan.
    """
    clip = splice.get("clip")
    loader, field, value = _inserted_loader(adapter, object_info, clip is not None)
    spec = object_info.get(loader) or {}
    outputs = spec.get("output") if isinstance(spec.get("output"), list) else []
    sources = {"MODEL": splice["model"], "CLIP": clip}
    for kind, wire in (("MODEL", "model"), ("CLIP", "clip"))[: 2 if clip else 1]:
        if kind not in outputs:
            raise LookupError(
                f"{loader} in this ComfyUI hands on no {kind}, so PixlStash "
                "cannot wire it in."
            )
        # Its inputs are checked too, not only its outputs: a fork naming them
        # something else would take the wiring and fail in ComfyUI's own
        # validation, after the run was queued - the failure this whole
        # pre-flight exists to happen before.
        if find_input_spec(spec, wire) is None:
            raise LookupError(
                f"{loader} in this ComfyUI takes no {wire} input, so PixlStash "
                "cannot wire it in."
            )
    for rewire in splice.get("rewires") or []:
        source = sources.get(rewire["type"])
        node = prompt_graph.get(rewire["node_id"])
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if source is None or not isinstance(inputs, dict):
            current = None
        else:
            current = inputs.get(rewire["field"])
        if source is None or current != [source["node_id"], source["output"]]:
            raise LookupError(
                f"Node {rewire['node_id']} no longer reads its {rewire['type']} "
                "where PixlStash planned the LoRA loader."
            )
    return loader, field, value


def _splice_loader(
    prompt_graph: dict,
    splice: dict,
    object_info: dict,
    loader: str,
    field: str,
    value: str,
) -> dict:
    """Add *loader* where *splice* says; ``{"node_id", "class_type"}`` of it."""
    clip = splice.get("clip")
    spec = object_info.get(loader) or {}
    outputs = spec["output"]
    node_id = str(
        max((int(k) for k in prompt_graph if str(k).isdigit()), default=0) + 1
    )
    inputs = _widget_defaults(spec)
    inputs[field] = value
    inputs["model"] = [splice["model"]["node_id"], splice["model"]["output"]]
    if clip:
        inputs["clip"] = [clip["node_id"], clip["output"]]
    prompt_graph[node_id] = {
        "class_type": loader,
        "inputs": inputs,
        "_meta": {"title": "LoRA (added by PixlStash)"},
    }
    for rewire in splice.get("rewires") or []:
        prompt_graph[rewire["node_id"]]["inputs"][rewire["field"]] = [
            node_id,
            outputs.index(rewire["type"]),
        ]
    return {"node_id": node_id, "class_type": loader}


# The core single-slot LoRA loaders a digest loader can stand in for, with the
# outputs each hands on, in order. Stackers are left alone: their other slots
# are other LoRAs, and one node cannot be half swapped.
_SWAPPABLE_LORA_LOADERS = {
    "LoraLoader": ("MODEL", "CLIP"),
    "LoraLoaderModelOnly": ("MODEL",),
}


def swap_to_adapter_loader(
    prompt_graph: dict, node_id: str, sha256: str, object_info: dict
) -> None:
    """Load node *node_id*'s LoRA through the ComfyUI-PixlStash loader, by digest.

    For a core loader naming a file this ComfyUI does not have, where the shelf
    knows the file: ``PixlStashAdapterLoader`` resolves *sha256* itself and
    fetches the file when it has to, so the LoRA is loaded rather than bypassed.
    The node keeps its id, its wiring and its strengths; only its class and its
    file widget change, so every consumer reads it where it did.

    Raises:
        LookupError: When the node is not a core single-slot LoRA loader, when
            this ComfyUI has no ComfyUI-PixlStash loader, or when that loader's
            outputs do not start with the ones the node's consumers read.
    """
    node = prompt_graph.get(node_id)
    class_type = node.get("class_type") if isinstance(node, dict) else None
    outputs = _SWAPPABLE_LORA_LOADERS.get(class_type)
    if outputs is None:
        raise LookupError(f"Node {node_id} ({class_type}) is not a single LoRA loader.")
    spec = object_info.get(PIXLSTASH_ADAPTER_LOADER)
    # The spec is ComfyUI's verbatim, from a third-party pack: a malformed one
    # is "cannot stand in", never an AttributeError that 500s the run.
    if not isinstance(spec, dict) or not spec:
        raise LookupError(
            f"This ComfyUI does not have ComfyUI-PixlStash, which could fetch the "
            f"LoRA by its hash. {PIXLSTASH_PACK_INSTALL_HINT}"
        )
    offered = spec.get("output") if isinstance(spec.get("output"), list) else []
    if tuple(offered[: len(outputs)]) != outputs:
        raise LookupError(
            f"{PIXLSTASH_ADAPTER_LOADER} in this ComfyUI does not hand on "
            f"{', '.join(outputs)} first, so it cannot stand in for {class_type}."
        )
    old = node.get("inputs") or {}
    inputs = _widget_defaults(spec)
    inputs["adapter_sha256"] = sha256
    for wire in ("model", "clip"):
        if wire in old:
            inputs[wire] = old[wire]
    model_strength = old.get("strength_model", old.get("strength"))
    if model_strength is not None:
        inputs["strength_model"] = model_strength
    if old.get("strength_clip") is not None:
        inputs["strength_clip"] = old["strength_clip"]
    node["class_type"] = PIXLSTASH_ADAPTER_LOADER
    node["inputs"] = inputs


# The stock savers a graph opened in ComfyUI gets a ComfyUI-PixlStash saver
# for, each with the input that carries what it saves. The PixlStash saver
# takes the stock node's own inputs under the same names.
PACK_SAVERS = {
    "SaveImage": ("PixlStashPictureSaver", "images"),
    "SaveVideo": ("PixlStashVideoSaver", "video"),
}


# The stock loaders a graph opened in ComfyUI gets one of the pack's id
# loaders for, each with the outputs its consumers read, in order. The pack's
# checkpoint loader loads a bare diffusion model too, as MODEL alone.
_PACK_ID_LOADERS = {
    "LoadImage": (PIXLSTASH_PICTURE_LOADER, ("IMAGE", "MASK")),
    "CheckpointLoaderSimple": (PIXLSTASH_CHECKPOINT_LOADER, ("MODEL", "CLIP", "VAE")),
    "UNETLoader": (PIXLSTASH_CHECKPOINT_LOADER, ("MODEL",)),
}
# The field each stock loader names its checkpoint by.
_CHECKPOINT_FIELDS = {"CheckpointLoaderSimple": "ckpt_name", "UNETLoader": "unet_name"}


# Every class `swap_in_pack_nodes` puts in or takes the place of, as the stock
# node it stands for. What a layout is matched on (`graph_structure`): which
# of a pair a graph holds follows what the shelf and the library hold on the
# day, and the layout is of either. A model-only LoRA loader reads as the full
# one, since the pack's loader stands in for both; their wiring tells them
# apart. So does a diffusion model's, since the pack's checkpoint loader
# stands in for it too. The VAE and CLIP loaders are put in by Open in
# ComfyUI's caller (`run_service.plan_pixlstash_swap`).
SWAPPED_CLASSES = {
    **{pack: stock for stock, (pack, _carried) in PACK_SAVERS.items()},
    PIXLSTASH_PICTURE_LOADER: "LoadImage",
    PIXLSTASH_CHECKPOINT_LOADER: "CheckpointLoaderSimple",
    "UNETLoader": "CheckpointLoaderSimple",
    "PixlStashVAELoader": "VAELoader",
    "PixlStashCLIPLoader": "CLIPLoader",
    PIXLSTASH_ADAPTER_LOADER: "LoraLoader",
    "LoraLoaderModelOnly": "LoraLoader",
    PIXLSTASH_CONTROLNET_LOADER: "ControlNetLoader",
    PIXLSTASH_UPSCALE_MODEL_LOADER: "UpscaleModelLoader",
}


# The stock loaders of one file the pack's loader names by digest instead:
# stock class -> (pack class, stock field, pack widget, output type).
_DIGEST_LOADERS = {
    "ControlNetLoader": (
        PIXLSTASH_CONTROLNET_LOADER,
        "control_net_name",
        CONTROLNET_LOADER_DIGEST,
        "CONTROL_NET",
    ),
    "UpscaleModelLoader": (
        PIXLSTASH_UPSCALE_MODEL_LOADER,
        "model_name",
        UPSCALE_MODEL_LOADER_DIGEST,
        "UPSCALE_MODEL",
    ),
}


# The pack's model loaders that name their file by digest, as the stock loader
# each stands in for: pack class -> ((pack widget, stock field), ...) per
# stock class, by how many of the widgets hold a digest.
_STOCK_OF_DIGEST_LOADERS = {
    "PixlStashVAELoader": {1: ("VAELoader", ("vae_name",))},
    "PixlStashCLIPLoader": {
        1: ("CLIPLoader", ("clip_name",)),
        2: ("DualCLIPLoader", ("clip_name1", "clip_name2")),
    },
    PIXLSTASH_CONTROLNET_LOADER: {1: ("ControlNetLoader", ("control_net_name",))},
    PIXLSTASH_UPSCALE_MODEL_LOADER: {1: ("UpscaleModelLoader", ("model_name",))},
}
_DIGEST_WIDGETS_OF = {
    "PixlStashVAELoader": ("vae_sha256",),
    "PixlStashCLIPLoader": ("clip_sha256", "clip_sha256_2"),
    PIXLSTASH_CONTROLNET_LOADER: (CONTROLNET_LOADER_DIGEST,),
    PIXLSTASH_UPSCALE_MODEL_LOADER: (UPSCALE_MODEL_LOADER_DIGEST,),
}
# Every model loader `as_stock_loaders` reads back.
STOCK_READ_CLASSES = frozenset({PIXLSTASH_CHECKPOINT_LOADER, *_DIGEST_WIDGETS_OF})


def as_stock_loaders(
    prompt_graph: dict,
    file_of_row: Callable[[str, Any], str | None],
    file_of_digest: Callable[[str], str | None],
) -> tuple[dict, list[dict]]:
    """*prompt_graph* with the pack's model loaders read as the stock ones.

    The reverse of the swaps Open in ComfyUI and a run make
    (:func:`swap_in_pack_nodes`, ``run_service.apply_pixlstash_swap``): a
    graph saved from ComfyUI holds them, and the screens that change a
    workflow's models (its model rows, *Use a set…*, a pick) name a loader
    by the file it loads. A run swaps the pack's loader in again wherever
    ComfyUI lacks the file, so the stock reading runs the same.

    ``PixlStashCheckpointLoader`` reads as ``CheckpointLoaderSimple`` where
    anything reads its CLIP or VAE, else as ``UNETLoader``: decided by the
    graph alone, so every read of one graph names the loader alike and an
    address written off one read is found in the next. The VAE, CLIP,
    ControlNet and upscale loaders read as the stock loader of their file (a
    CLIP loader holding two as ``DualCLIPLoader``). A node keeps its id and
    its wires. One whose row or digest names no single file stays as it is.
    LoRA loaders are not model loaders here: the chain reads them by digest.

    Args:
        file_of_row: A checkpoint loader's ``(checkpoint_id, shelf)`` -> the
            file that row of this hub's shelf names, or ``None``.
        file_of_digest: A SHA-256 -> the one file of that digest, or ``None``.

    Returns:
        ``(graph, [{node_id, was, now}])``: a new graph, *prompt_graph*
        untouched, and each node read back.
    """
    graph = dict(prompt_graph)
    done = []
    for node_id, node in prompt_graph.items():
        if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
            continue
        was = node.get("class_type")
        inputs = node["inputs"]
        if was == PIXLSTASH_CHECKPOINT_LOADER:
            row = inputs.get(SHELF_ID_FIELD)
            file = file_of_row(str(row), inputs.get("shelf")) if row else None
            if not file:
                continue
            whole = any(
                is_link(value) and str(value[0]) == str(node_id) and value[1] != 0
                for other in prompt_graph.values()
                if isinstance(other, dict) and isinstance(other.get("inputs"), dict)
                for value in other["inputs"].values()
            )
            # The cast the swap carried onto the pack's loader goes back.
            cast = inputs.get(CHECKPOINT_LOADER_CAST)
            now, fields = (
                ("CheckpointLoaderSimple", {"ckpt_name": file})
                if whole
                else (
                    "UNETLoader",
                    {
                        "unet_name": file,
                        CHECKPOINT_LOADER_CAST: cast
                        if isinstance(cast, str) and cast
                        else "default",
                    },
                )
            )
        elif was in _DIGEST_WIDGETS_OF:
            digests = [
                value
                for value in (inputs.get(w) for w in _DIGEST_WIDGETS_OF[was])
                if isinstance(value, str) and value
            ]
            stock = _STOCK_OF_DIGEST_LOADERS[was].get(len(digests))
            files = [file_of_digest(digest.lower()) for digest in digests]
            if stock is None or not all(files):
                continue
            now, names = stock
            fields = dict(zip(names, files))
            if "type" in inputs:
                fields["type"] = inputs["type"]
        else:
            continue
        links = {name: value for name, value in inputs.items() if is_link(value)}
        graph[node_id] = {**node, "class_type": now, "inputs": {**fields, **links}}
        done.append({"node_id": str(node_id), "was": was, "now": now})
    return graph, done


def _stands_in(spec: Any, outputs: tuple[str, ...], inputs: dict) -> bool:
    """Whether the pack node *spec* can take a stock loader's place: it hands
    on *outputs* first, and has a widget for every one of *inputs*. A pack
    from before the widget that says whose an id is has no place for it, and
    an id put in without it is one PixlStash would not trust again."""
    if not isinstance(spec, dict):
        return False
    offered = spec.get("output") if isinstance(spec.get("output"), list) else []
    return tuple(offered[: len(outputs)]) == outputs and all(
        find_input_spec(spec, name) is not None for name in inputs
    )


def swap_in_pack_nodes(
    prompt_graph: dict,
    object_info: dict,
    lora_digest: Callable[[str], str | None],
    *,
    pictures: dict[str, int] | None = None,
    keep_loaders: frozenset[str] = frozenset(),
    library_uuid: str | None = None,
    checkpoint_id: Callable[[str], str | None] | None = None,
    shelf_uuid: str | None = None,
    controlnet_digest: Callable[[str], str | None] | None = None,
    upscaler_digest: Callable[[str], str | None] | None = None,
) -> list[dict]:
    """Put ComfyUI-PixlStash nodes where a graph has the stock ones, in place.

    For a graph that is opened in ComfyUI and queued there by hand: a stock
    saver writes a file PixlStash never hears of, where the pack's saver sends
    the picture or video back. ``SaveImage`` and ``SaveVideo`` become the
    pack's savers on the same inputs, and a core single-slot LoRA loader whose
    file *lora_digest* can name becomes ``PixlStashAdapterLoader``
    (:func:`swap_to_adapter_loader`), and a ``ControlNetLoader`` whose file
    *controlnet_digest* can name becomes ``PixlStashControlNetLoader``, as an
    ``UpscaleModelLoader`` whose file *upscaler_digest* can name becomes
    ``PixlStashUpscaleModelLoader``. Every node keeps its id and its wiring.

    The two loaders that name a row by its id are swapped in only with the
    widget that says whose the id is, since an id without it is not trusted
    in a graph read back out of a picture (#1521), and a picture queued from
    the opened graph is one the workflow may run from next:

    * ``LoadImage`` becomes ``PixlStashPictureLoader`` on the picture
      *pictures* names for the node, of library *library_uuid*, and empty
      where it names none: that loader then picks pictures by its own sort
      until the owner browses for one. One whose file name is wired in from
      another node stays, unless *pictures* names its picture.
    * ``CheckpointLoaderSimple`` and ``UNETLoader`` become
      ``PixlStashCheckpointLoader`` on the row *checkpoint_id* names for their
      file, of shelf *shelf_uuid*.

    A saver's setting the pack's saver has no place for (Save Video's
    ``codec``) is left to the pack's own default. A node is left as it is
    where this ComfyUI lacks the pack's class or has one that cannot stand in
    (:func:`_stands_in`: a diffusion model's loader that casts its weights,
    ``weight_dtype``, on a pack whose loader has no cast), where the stock
    node has a wire the pack's has no place for, and where nothing is wired
    into a saver. A cast goes with the file onto the pack's loader.

    Args:
        lora_digest: A ``lora_name`` -> the SHA-256 the pack's loader can
            load it by, or ``None``.
        pictures: ``{node_id: picture id}`` for each ``LoadImage`` whose
            picture this library is known to hold; any other opens empty.
            ``None`` swaps no ``LoadImage``.
        library_uuid: The library those ids are of.
        keep_loaders: ``LoadImage`` node ids left as they are whatever
            *pictures* says: an upload that carries what the pack's loader,
            fetching by id, cannot (a selection's mask).
        checkpoint_id: A ``ckpt_name`` -> the shelf row the pack's loader can
            load it by, or ``None``. The caller answers only where that
            loader can read the file: it cannot fetch one.
        shelf_uuid: The shelf those rows are on.
        controlnet_digest: A ``control_net_name`` -> the SHA-256 the pack's
            loader can load it by, or ``None``.
        upscaler_digest: An upscale loader's ``model_name`` -> the same.

    Returns:
        ``[{node_id, was, now}]`` for every node swapped.
    """
    swapped = []
    for node_id, node in prompt_graph.items():
        if not isinstance(node, dict):
            continue
        was = node.get("class_type")
        old = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
        if was in PACK_SAVERS:
            now, carried = PACK_SAVERS[was]
            spec = object_info.get(now)
            if not isinstance(spec, dict):
                continue
            declared = spec.get("input") or {}
            takes = {
                name
                for group in ("required", "optional")
                for name in (declared.get(group) or {})
            }
            # A nested input ("format.codec") is its root's to declare. A
            # setting it does not declare takes the pack saver's default; a
            # wire it has no place for keeps the stock saver.
            undeclared = {
                name: value
                for name, value in old.items()
                if str(name).split(".")[0] not in takes
            }
            if not is_link(old.get(carried)) or any(
                is_link(value) for value in undeclared.values()
            ):
                continue
            node["class_type"] = now
            node["inputs"] = {
                **_widget_defaults(spec),
                **{
                    name: value for name, value in old.items() if name not in undeclared
                },
            }
        elif was in _SWAPPABLE_LORA_LOADERS:
            name = old.get("lora_name")
            sha256 = lora_digest(name) if isinstance(name, str) else None
            if not sha256:
                continue
            try:
                swap_to_adapter_loader(prompt_graph, node_id, sha256, object_info)
            except LookupError as exc:
                logger.warning(
                    "LoRA loader %s (%s) keeps its file %s rather than load it "
                    "through %s: %s",
                    node_id,
                    was,
                    name,
                    PIXLSTASH_ADAPTER_LOADER,
                    exc,
                )
                continue
            now = PIXLSTASH_ADAPTER_LOADER
        elif was in _PACK_ID_LOADERS:
            now, outputs = _PACK_ID_LOADERS[was]
            owned = None
            if was == "LoadImage" and str(node_id) in keep_loaders:
                continue
            if was == "LoadImage":
                picture_id = (pictures or {}).get(str(node_id))
                # Empty where the library holds no picture of the file: the
                # owner browses for one. Not over a wire, which would go.
                if (
                    pictures is not None
                    and library_uuid
                    and (picture_id is not None or not is_link(old.get("image")))
                ):
                    owned = {
                        PICTURE_LOADER_IDS: ""
                        if picture_id is None
                        else str(picture_id),
                        PICTURE_LOADER_LIBRARY: library_uuid,
                    }
            else:
                name = old.get(_CHECKPOINT_FIELDS[was])
                cast = old.get(CHECKPOINT_LOADER_CAST, "default")
                row = (
                    checkpoint_id(name)
                    if checkpoint_id
                    and shelf_uuid
                    and isinstance(name, str)
                    # A cast wired in from another node has no place to go.
                    and isinstance(cast, str)
                    else None
                )
                if row:
                    owned = {
                        CHECKPOINT_LOADER_ID: str(row),
                        CHECKPOINT_LOADER_SHELF: shelf_uuid,
                    }
                    # The owner's fp8 choice goes with the file. A pack whose
                    # loader cannot cast has no widget for it, so the stock
                    # node stays rather than lose it.
                    if cast != "default":
                        owned[CHECKPOINT_LOADER_CAST] = cast
            spec = object_info.get(now)
            if owned is None or not _stands_in(spec, outputs, owned):
                continue
            node["class_type"] = now
            node["inputs"] = {**_widget_defaults(spec), **owned}
        elif was in _DIGEST_LOADERS:
            now, field, widget, output = _DIGEST_LOADERS[was]
            of = {
                "ControlNetLoader": controlnet_digest,
                "UpscaleModelLoader": upscaler_digest,
            }[was]
            name = old.get(field)
            sha256 = of(name) if of and isinstance(name, str) else None
            spec = object_info.get(now)
            digest = {widget: sha256}
            if not sha256 or not _stands_in(spec, (output,), digest):
                continue
            node["class_type"] = now
            node["inputs"] = {**_widget_defaults(spec), **digest}
        else:
            continue
        # A title that was only the stock node's name would call the new node
        # by the old one's: it takes the name ComfyUI gives the new node.
        meta = node.get("_meta")
        titles = {was, (object_info.get(was) or {}).get("display_name")}
        if isinstance(meta, dict) and meta.get("title") in titles:
            shown = (object_info.get(now) or {}).get("display_name")
            node["_meta"] = {**meta, "title": shown if shown else now}
        swapped.append({"node_id": str(node_id), "was": was, "now": now})
    return swapped


def bypass_node(prompt_graph: dict, node_id: str, object_info: dict) -> None:
    """Take one node out of the chain, wiring its consumers to its own inputs.

    This is ComfyUI's own bypass - a node set to mode 4 - carried out on the
    API-format graph rather than in the editor: each output is answered by the
    node's **first input of the same type**, so a ``LoraLoader``'s MODEL and
    CLIP consumers read the checkpoint directly and the adapter is simply never
    applied. The inverse of :func:`plan_lora_insertion` / :func:`insert_adapter`,
    which splice a loader in, and typed from ``object_info`` for the same reason
    they are: a link in an API graph is ``[node_id, output_index]`` with no type
    on it, and a consumer's input name is a guess.

    Mutates *prompt_graph* in place, and only once every consumer has been
    checked: a graph half rewired around a node that is still there is worse
    than one that refused.

    Args:
        prompt_graph: The API-format graph to mutate.
        node_id: The node to take out.
        object_info: The map from :func:`fetch_object_info`.

    Raises:
        LookupError: When the node is not in the graph, when this ComfyUI does
            not say what it hands on, or when something reads an output no
            input of the same type can stand in for - which would leave that
            consumer wired to nothing.
    """
    node = (prompt_graph or {}).get(node_id)
    if not isinstance(node, dict):
        raise LookupError(f"Node {node_id} is not in this graph.")
    class_type = node.get("class_type")
    spec = object_info.get(class_type)
    outputs = spec.get("output") if isinstance(spec, dict) else None
    if not isinstance(outputs, list):
        raise LookupError(
            f"This ComfyUI does not say what {class_type} (node {node_id}) hands "
            "on, so PixlStash cannot tell what would take its place."
        )
    inputs = node.get("inputs")
    inputs = inputs if isinstance(inputs, dict) else {}
    # Output index -> the link that answers it once this node is gone. A widget
    # value cannot: what is being replaced is a connection.
    passthrough: dict[int, list] = {}
    for index, out_type in enumerate(outputs):
        for field, value in inputs.items():
            if not is_link(value):
                continue
            declared = find_input_spec(spec, field)
            if declared is not None and declared[0] == out_type:
                passthrough[index] = value
                break
    rewires: list[tuple[dict, str, list]] = []
    for other_id, other in (prompt_graph or {}).items():
        other_inputs = other.get("inputs") if isinstance(other, dict) else None
        if not isinstance(other_inputs, dict):
            continue
        for field, value in other_inputs.items():
            if not is_link(value) or value[0] != node_id:
                continue
            if value[1] not in passthrough:
                raise LookupError(
                    f"Node {other_id} reads output {value[1]} of {class_type} "
                    f"(node {node_id}), which takes no input of the same kind, "
                    "so there is nothing to put in its place."
                )
            rewires.append((other_inputs, field, passthrough[value[1]]))
    for other_inputs, field, link in rewires:
        other_inputs[field] = list(link)
    del prompt_graph[node_id]


def bypass_stage(prompt_graph: dict, group: str, object_info: dict) -> list[dict]:
    """Switch one optional stage (an upscale, a FaceDetailer pass) off (#1621).

    The intermediate-save stage is the exception to the next paragraph: its
    nodes are :func:`~pixlstash.services.workflow_identity.intermediate_saves`'.

    Every node :func:`~pixlstash.services.workflow_identity.stage_groups` puts
    in *group* goes through :func:`bypass_node`, consumers before what they read,
    so a FaceDetailer reading another's pipe is taken out first. A node with no
    linked input (``UpscaleModelLoader``, ``SAMLoader``, a detector provider)
    is not bypassed: it has nothing to stand in for it, and once what read it
    is gone it is pruned with everything else the stage alone kept alive.

    **Pruned** is only a node some output read before and none reads now: a
    left-over model loader would otherwise be judged as a missing model and
    refuse a run that does not need it. Nodes that were already dead are left
    as they were. **A duplicate save is dropped**: an output node rewired onto
    exactly the links another output node of its class reads, which is what a
    graph saving before and after the upscale becomes. Widgets are not
    compared - the two saves differ by ``filename_prefix`` and still save one
    image twice - and the untouched save is the one kept.

    All or nothing: the stage is taken out of a copy, and *prompt_graph* is
    rewritten only once every node of it has been.

    Args:
        prompt_graph: The API-format graph, mutated in place.
        group: A ``workflow_identity.SPECIAL_GROUPS`` entry.
        object_info: The map from :func:`fetch_object_info`.

    Returns:
        ``[{"node_id", "class_type", "action"}, …]``, ``action`` being
        ``bypassed``, ``pruned`` or ``duplicate_save``; empty when the graph has
        no such stage.

    Raises:
        LookupError: A node of the stage cannot be bypassed - something reads an
            output (a FaceDetailer's MASK or DETAILER_PIPE) that no input of the
            same type can stand in for, or this ComfyUI does not know the class.
    """
    # Local: workflow_identity imports this module.
    from pixlstash.services.workflow_identity import (
        INTERMEDIATE_SAVE,
        SEED_VARIANCE,
        UPSCALE,
        seedvr2_upscalers,
        intermediate_saves,
        stage_groups,
    )

    graph = deepcopy(prompt_graph)
    live_before = live_node_ids(graph, object_info)
    reduced = reduce_api_graph(graph)
    # An intermediate save is read off the wiring, not a class: the saves the
    # core rule drops. A save hands nothing on, so bypassing it removes it,
    # and the decode only it read is pruned below.
    staged = (
        intermediate_saves(reduced)
        if group == INTERMEDIATE_SAVE
        else {
            n for n, node_group in stage_groups(reduced).items() if node_group == group
        }
    )
    # The SeedVR2 nodes `special_groups` shows the stage for. Their loaders are
    # pruned once unread.
    seedvr2 = seedvr2_upscalers(reduced) if group == UPSCALE else set()
    staged |= seedvr2
    in_stage = {n for n in staged if live_before is None or n in live_before}
    reads = {
        str(node_id): {
            str(value[0])
            for value in (node.get("inputs") or {}).values()
            if is_link(value) and isinstance(graph.get(str(value[0])), dict)
        }
        for node_id, node in graph.items()
        if isinstance(node, dict)
    }
    try:
        order = list(TopologicalSorter(reads).static_order())
    except CycleError as exc:
        raise LookupError(
            f"This graph loops back on itself ({exc.args[1]}), so PixlStash "
            f"cannot tell what the {group.replace('_', ' ')} stage feeds."
        ) from exc
    read_by: dict[str, set[str]] = {node_id: set() for node_id in reads}
    for node_id, sources in reads.items():
        for source in sources:
            read_by[source].add(node_id)

    def reach(start: str, edges: dict[str, set[str]]) -> set[str]:
        seen: set[str] = set()
        pending = list(edges[start])
        while pending:
            node_id = pending.pop()
            if node_id not in seen:
                seen.add(node_id)
                pending.extend(edges[node_id])
        return seen

    def samplers(nodes: set[str]) -> set[str]:
        # ComfyUI runs only what an output reads, so a dead sampler is no pass.
        return {
            n
            for n in nodes
            if n not in in_stage
            and (live_before is None or n in live_before)
            and _samples(graph[n].get("class_type"))
        }

    # A stage runs after the picture is made. A node of the group that feeds a
    # sampler outside it is not one: with no sampler before it, it prepares an
    # input (img2img's resize) and stays; with one, it is a hires fix in pixel
    # space whose re-encode and second sampler `node_groups` does not claim,
    # so taking only the upscale out would leave a pass nobody asked for.
    # Seed variance works on the conditioning, so it feeds its sampler by
    # definition and the rule does not apply. SeedVR2 shows the stage wherever
    # it runs, so one that feeds a sampler is refused rather than left in
    # place, which would make the switch do nothing.
    for node_id in sorted(
        in_stage if group != SEED_VARIANCE else (), key=_node_order_key
    ):
        feeds = samplers(reach(node_id, read_by))
        if not feeds:
            continue
        if not samplers(reach(node_id, reads)) and node_id not in seedvr2:
            in_stage.discard(node_id)
            continue
        raise LookupError(
            f"The {group.replace('_', ' ')} stage cannot be switched off: node "
            f"{node_id} ({graph[node_id].get('class_type')}) feeds another "
            f"sampling pass (node {min(feeds, key=_node_order_key)}), which "
            "would still run."
        )
    if not in_stage:
        return []
    changes: list[dict] = []
    outputs_before = {
        node_id: deepcopy(graph[node_id].get("inputs"))
        for node_id in _output_ids(graph, object_info)
    }
    for node_id in reversed(order):
        if node_id not in in_stage:
            continue
        inputs = graph[node_id].get("inputs") or {}
        if not any(is_link(value) for value in inputs.values()):
            continue
        class_type = graph[node_id].get("class_type")
        try:
            bypass_node(graph, node_id, object_info)
        except LookupError as exc:
            raise LookupError(
                f"The {group.replace('_', ' ')} stage cannot be switched off: "
                f"node {node_id} ({class_type}) cannot be bypassed. {exc}"
            ) from exc
        changes.append(
            {"node_id": node_id, "class_type": class_type, "action": "bypassed"}
        )
    live_after = live_node_ids(graph, object_info)
    if live_before is not None and live_after is not None:
        for node_id in sorted(live_before - live_after, key=_node_order_key):
            if node_id in graph:
                changes.append(
                    {
                        "node_id": node_id,
                        "class_type": graph[node_id].get("class_type"),
                        "action": "pruned",
                    }
                )
                del graph[node_id]
    rewired = {
        node_id
        for node_id, inputs in outputs_before.items()
        if node_id in graph and graph[node_id].get("inputs") != inputs
    }
    kept: set[tuple] = set()
    for node_id in sorted(
        outputs_before, key=lambda n: (n in rewired, _node_order_key(n))
    ):
        if node_id not in graph:
            continue
        node = graph[node_id]
        links = tuple(
            sorted(
                (str(field), str(value[0]), int(value[1]))
                for field, value in (node.get("inputs") or {}).items()
                if is_link(value)
            )
        )
        key = (node.get("class_type"), links)
        if links and key in kept and node_id in rewired:
            changes.append(
                {
                    "node_id": node_id,
                    "class_type": node.get("class_type"),
                    "action": "duplicate_save",
                }
            )
            del graph[node_id]
            continue
        kept.add(key)
    logger.info(
        "The %s stage is switched off for this run: %s",
        group,
        ", ".join(f"{c['action']} #{c['node_id']} {c['class_type']}" for c in changes),
    )
    prompt_graph.clear()
    prompt_graph.update(graph)
    return changes


# ── The LoRA chain (#1478) ──────────────────────────────────────────────────
#
# A LoRA loader patches what the model source hands out and everything below it
# reads the result, so the loaders between the source and the sampler are a
# CHAIN and their order is the order a run applies them. The editor reads that
# chain (`read_lora_chain`), the owner rearranges it, and the whole new chain is
# planned (`plan_lora_chain`) and carried out (`apply_lora_chain`) in one go, so
# four gestures make one new workflow rather than four. A deleted loader goes
# through `bypass_node`, the removal primitive the insertion pair's inverse
# already is; a new one is `_inserted_loader`'s choice at `_widget_defaults`, as
# `insert_adapter` makes it. Every link is typed from `object_info`, never from
# an input's name, for the reason the insertion planner gives.


def lora_display_name(value: str) -> str:
    """A LoRA as the owner reads it: the file's basename, without its extension."""
    base = _normalize_filename(str(value or "")).rsplit("/", 1)[-1]
    stem, dot, ext = base.rpartition(".")
    if dot and stem and f".{ext.lower()}" in MODEL_EXTENSIONS:
        return stem
    return base


def _node_order_key(node_id: str) -> tuple:
    """Numeric ids in number order, a subgraph id (``75:83``) after them."""
    text = str(node_id)
    return (0, int(text), text) if text.isdigit() else (1, 0, text)


def _input_of_type(node_spec: dict, kind: str) -> str | None:
    """The first input *node_spec* declares as *kind*, or ``None``."""
    inputs = node_spec.get("input") if isinstance(node_spec, dict) else None
    for group in ("required", "optional"):
        for field, entry in ((inputs or {}).get(group) or {}).items():
            if isinstance(entry, (list, tuple)) and entry and entry[0] == kind:
                return field
    return None


def _chain_loader(node_id: str, node: dict, object_info: dict) -> dict | None:
    """This node as a link of the chain, ``None`` when it loads no LoRA slot.

    A node counts when it carries exactly one LoRA slot
    :func:`detect_lora_targets` can read, and ComfyUI says it takes a MODEL in
    and hands one on - which is what makes it a link rather than a leaf.

    Anything else that loads a LoRA - a stacker with several slots, a node
    that takes no model in (a character prompt builder), one with nothing
    wired into its model - is ``None`` too: an ordinary node of the graph,
    which loaders can go in front of or after, but not one this chain edits.

    A class this ComfyUI lacks is ``None`` as well: its wiring cannot be read,
    so it cannot be moved, but loaders can still go around it.
    """
    inputs = node["inputs"]
    class_type = node.get("class_type")
    slots = detect_lora_targets({node_id: node})
    # A stacker numbers its slots, or the rows they stand in. Its slots are one
    # node, so they cannot be put in order against other loaders.
    numbered = [
        f for f in inputs if f != "lora_name" and LORA_FILENAME_FIELD_RE.match(str(f))
    ]
    if not slots and not numbered:
        return None
    if numbered or len(slots) != 1:
        logger.info(
            "Node %s (%s) holds several LoRAs, so it is left in the graph as it "
            "is rather than edited as a link of the chain.",
            node_id,
            class_type,
        )
        return None
    spec = object_info.get(class_type)
    if not isinstance(spec, dict):
        logger.info(
            "Node %s (%s) loads a LoRA and this ComfyUI does not have its class, "
            "so it is left in the graph as it is rather than edited as a link.",
            node_id,
            class_type,
        )
        return None
    outputs = spec.get("output") if isinstance(spec.get("output"), list) else []
    model_field = _input_of_type(spec, "MODEL")
    clip_field = _input_of_type(spec, "CLIP")
    if (
        model_field is None
        or "MODEL" not in outputs
        or (clip_field is not None and "CLIP" not in outputs)
        or any(
            field is not None and not is_link(inputs.get(field))
            for field in (model_field, clip_field)
        )
    ):
        logger.info(
            "Node %s (%s) loads a LoRA but is not wired as a LoRA loader is, so "
            "it is left in the graph as it is rather than edited as a link.",
            node_id,
            class_type,
        )
        return None
    slot = slots[0]
    return {
        **slot,
        "name": lora_display_name(slot["value"]),
        "model_field": model_field,
        "clip_field": clip_field,
        "model_out": outputs.index("MODEL"),
        "clip_out": outputs.index("CLIP") if clip_field is not None else None,
    }


def _walk_chain(
    head: str,
    loaders: dict,
    readers: dict,
    wire: str,
    out: str,
) -> list[str]:
    """The loaders from *head* on, each the only reader of the one before.

    **A branch ends the chain.** When a loader's output is read by the next
    loader AND by something else (a second sampler pass reading the model
    before its extra LoRA), the chain stops at that loader: everything after
    the branch reads it, so a LoRA added at the end reaches both, and the
    loaders past the branch are left as ordinary nodes.
    """
    order = [head]
    current = head
    while True:
        read_by = readers.get((current, loaders[current][out]), [])
        chained = [
            link
            for link in read_by
            if link["node_id"] in loaders
            and link["node_id"] not in order
            and link["field"] == loaders[link["node_id"]][wire]
        ]
        if not chained or len(read_by) > 1:
            return order
        current = chained[0]["node_id"]
        order.append(current)


def _readers_named(sinks: list[dict], rail: bool) -> tuple[str, int]:
    """The nodes behind *sinks* in a few words, and how many there are.

    A node reading only CLIP off the chain is a text encoder - by what it reads,
    not by its class name - and several are counted rather than listed.
    ``rail`` spells a node ``KSampler #7``, otherwise ``#7 KSampler``.
    """
    nodes: dict[str, dict] = {}
    for sink in sinks:
        entry = nodes.setdefault(
            sink["node_id"], {"cls": str(sink["class_type"] or "node"), "types": set()}
        )
        entry["types"].add(sink["type"])

    def named(node_id: str) -> str:
        cls = nodes[node_id]["cls"]
        return f"{cls} #{node_id}" if rail else f"#{node_id} {cls}"

    encoders = [n for n, entry in nodes.items() if entry["types"] == {"CLIP"}]
    parts = [named(n) for n in nodes if n not in encoders]
    if len(encoders) > 1:
        parts.append(f"{len(encoders)} text encoders")
    elif encoders:
        parts.append(named(encoders[0]))
    joined = (
        " and ".join(parts)
        if len(parts) < 3
        else (", ".join(parts[:-1]) + f" and {parts[-1]}")
    )
    return joined, len(nodes)


def _readers_phrase(sinks: list[dict], kind: str, noun: str) -> str | None:
    """``"KSampler #7 reads model"`` / ``"2 text encoders read clip"``."""
    of_kind = [sink for sink in sinks if sink["type"] == kind]
    if not of_kind:
        return None
    joined, count = _readers_named(of_kind, rail=True)
    return f"{joined} {'reads' if count == 1 else 'read'} {noun}"


def _sink_summary(sinks: list[dict]) -> str | None:
    """``KSampler #7 reads model · 2 text encoders read clip``, or ``None``."""
    summary = " · ".join(
        phrase
        for phrase in (
            _readers_phrase(sinks, "MODEL", "model"),
            _readers_phrase(sinks, "CLIP", "clip"),
        )
        if phrase
    )
    return summary or None


def _pass_of(graph: dict, links: list[dict], starts: list[str]) -> dict:
    """The sampler a lane's model reaches, as the owner names that pass.

    Searched breadth first down every link from the lane's readers, nearest
    first, for a node whose class is a sampler (``KSampler``,
    ``SamplerCustomAdvanced``): a model patch, a guider or a scheduler is on the
    way to one, and the pass is named by what samples it. A lane that reaches
    no sampler (a face detailer) is named by the first node its model stops at.
    ``title`` is the node's ComfyUI title when the owner gave it one, ``None``
    when it is only the class name again.
    """
    onward: dict[str, set[str]] = {}
    for node_id, node in graph.items():
        for value in ((node or {}).get("inputs") or {}).values():
            if is_link(value):
                onward.setdefault(str(value[0]), set()).add(str(node_id))
    seen: set[str] = set()
    level = sorted({str(n) for n in starts}, key=_node_order_key)
    found = None
    while level and found is None:
        seen.update(level)
        found = next(
            (n for n in level if _samples((graph.get(n) or {}).get("class_type"))),
            None,
        )
        level = sorted(
            {m for n in level for m in onward.get(n, ()) if m not in seen},
            key=_node_order_key,
        )
    if found is None:
        # No sampler downstream: follow the model while it goes one way.
        found = str(sorted(starts, key=_node_order_key)[0])
        visited: set[str] = set()
        while found not in visited:
            visited.add(found)
            model_onward = {
                link["node_id"]
                for link in links
                if link["type"] == "MODEL" and str(link["source"][0]) == found
            }
            if len(model_onward) != 1:
                break
            found = next(iter(model_onward))
    node = graph.get(found) or {}
    class_type = node.get("class_type")
    title = str((node.get("_meta") or {}).get("title") or "").strip()
    return {
        "node_id": found,
        "class_type": class_type,
        "title": title if title and title != class_type else None,
    }


def _meeting_of(graph: dict, sinks: list[dict]) -> str | None:
    """A lane's name by the inputs its model enters, for lanes that meet again.

    ``Switch (Model) #22, on_true``: the input is what tells the sides apart.
    Every input the lane's model feeds is named, since an edit to the lane
    rewires them all. ``None`` when nothing reads the lane's model.
    """
    named = []
    for sink in sinks:
        if sink["type"] != "MODEL":
            continue
        meta = (graph.get(sink["node_id"]) or {}).get("_meta") or {}
        title = str(meta.get("title") or "").strip() or sink["class_type"] or "node"
        named.append(f"{title} #{sink['node_id']}, {sink['field']}")
    return " and ".join(named) or None


def _samples(class_type: Any) -> bool:
    """Whether *class_type* reads as a sampler a pass is named by.

    By name, since ``object_info`` does not say. ``Unsampler`` (an inversion
    step) reads the model on the way to the real sampler and is not one.
    ``KSamplerSelect`` and its kin take no link, so a search down the links
    never reaches them.
    """
    name = str(class_type or "").lower()
    return "sampler" in name and not name.startswith("unsampler")


def pass_label(lane: dict) -> str:
    """A lane as the owner reads it: its sampler's title, else ``KSampler #15``."""
    found = lane["pass"]
    return found.get("title") or (
        f"{found.get('class_type') or 'node'} #{found['node_id']}"
    )


def _model_downstream(links: list[dict], node_id: str) -> set[str]:
    """Every node the model handed on by *node_id* reaches."""
    found: set[str] = set()
    pending = [str(node_id)]
    while pending:
        current = pending.pop()
        for link in links:
            if (
                link["type"] == "MODEL"
                and str(link["source"][0]) == current
                and link["node_id"] not in found
            ):
                found.add(link["node_id"])
                pending.append(link["node_id"])
    return found


def read_lora_chain(prompt_graph: dict, object_info: dict) -> dict:
    """The graph's LoRA loaders in the order a run applies them, typed by ComfyUI.

    The chain runs from an **anchor** - the output the first loader reads, or
    with no loader the model source :func:`plan_lora_insertion` would splice
    after - through each loader in turn to the **sinks**, every input reading
    the last loader's output. The CLIP chain is read the same way over the
    loaders that carry one, and must pass them in the same order the MODEL
    chain does. A model-only loader sits in the MODEL chain alone.

    **Where the model goes several ways, the chain is a tree.** The loaders
    every pass reads are the trunk (``loaders``), and each node reading the
    fork - a base sampler, a hires pass, a detailer - starts a **lane** of its
    own with the loaders only it reads. A fork straight at the anchor has an
    empty trunk. A workflow loading **several models** (Wan 2.2's high and low
    noise) has no trunk at all: ``model_source`` is ``None`` and each lane
    starts at its own model. A lane's CLIP, when its loaders carry one, must
    come off the trunk's CLIP end.

    Returns:
        ``{"model_source": {"node_id", "class_type", "output"} or None,
        "clip_source": … or None, "loaders": [{…detect_lora_targets slot,
        "name", "model_field", "clip_field", "model_out", "clip_out"}, …],
        "sinks": [{"node_id", "class_type", "field", "type"}, …],
        "sink_summary": str or None, "lanes": [{"source": … or None,
        "pass": {"node_id", "class_type", "title"}, "loaders", "sinks",
        "sink_summary"}, …], "branch_note": str or None}``. ``lanes`` is
        empty for a straight chain; for a tree the trunk's ``sinks`` are only
        what reads its CLIP, since every reader of its model is a lane.

    Raises:
        LookupError: With the owner-facing sentence, when the chain cannot be
            edited honestly: no model source, a link neither end can type,
            loaders that do not start from one place, a second model that
            itself goes several ways, CLIP passed in another order than the
            model, or a loader output something else reads. A node loading a
            LoRA some other way (a stacker, rgthree's dicts, a prompt tag, a
            character prompt builder) is not one: it stays in the graph as an
            ordinary node, so a chain can always be built in the MODEL path
            around it.
    """
    graph = _live_graph(prompt_graph or {}, object_info)
    loaders: dict[str, dict] = {}
    for raw_id, node in graph.items():
        if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
            continue
        node_id = str(raw_id)
        loader = _chain_loader(node_id, node, object_info)
        if loader is not None:
            loaders[node_id] = loader
    links = _model_links(graph, object_info)
    roots = [(str(node_id), output) for node_id, output in _sources(links, "MODEL")]
    if not roots:
        raise LookupError(
            "PixlStash could not find the model this workflow loads, so there is "
            "no chain of LoRAs to edit."
        )
    # Any OTHER output of a loader being read would be dropped by a move.
    for raw_id, node in graph.items():
        for field, value in ((node or {}).get("inputs") or {}).items():
            if not is_link(value) or str(value[0]) not in loaders:
                continue
            loader = loaders[str(value[0])]
            if value[1] not in (loader["model_out"], loader["clip_out"]):
                raise LookupError(
                    f"Node {raw_id} reads output {value[1]} of loader "
                    f"#{value[0]}, which is not its model or its CLIP, so "
                    "PixlStash cannot move that loader. Change it in ComfyUI."
                )
    readers: dict[tuple, list[dict]] = {}
    for link in links:
        readers.setdefault((str(link["source"][0]), link["source"][1]), []).append(link)

    def link_of(end: tuple) -> dict:
        return {
            "node_id": end[0],
            "class_type": graph[end[0]].get("class_type"),
            "output": end[1],
        }

    def input_of(node_id: str, wire: str) -> tuple:
        source = graph[node_id]["inputs"][loaders[node_id][wire]]
        return (str(source[0]), source[1])

    def readers_by_node(end: tuple) -> dict[str, list[dict]]:
        by_node: dict[str, list[dict]] = {}
        for link in readers.get(end, []):
            by_node.setdefault(link["node_id"], []).append(link)
        return by_node

    def run_from(by_node: dict[str, list[dict]]) -> list[str]:
        """The loaders from the lone reader in *by_node* on, if it is a loader."""
        if len(by_node) != 1:
            return []
        node_id, reads = next(iter(by_node.items()))
        if node_id not in loaders or not any(
            link["field"] == loaders[node_id]["model_field"] for link in reads
        ):
            return []
        return _walk_chain(node_id, loaders, readers, "model_field", "model_out")

    trunk: list[str] = []
    # Each lane as read: where it starts, its loaders, and - for a lane with no
    # loader off a shared fork - the one node that reads the fork for it.
    lanes: list[dict] = []
    if len(roots) > 1:
        model_source = None
        fork = None
        for root in roots:
            by_node = readers_by_node(root)
            if len(by_node) > 1:
                raise LookupError(
                    f"This workflow loads {len(roots)} models, and the one from "
                    f"#{root[0]} {graph[root[0]].get('class_type')} goes several "
                    "ways, so there is no single chain of LoRAs to edit for it. "
                    "Change them in ComfyUI."
                )
            lanes.append(
                {
                    "source": link_of(root),
                    "start": root,
                    "order": run_from(by_node),
                    "own": None,
                }
            )
    else:
        anchor = roots[0]
        if loaders:
            heads = [n for n in loaders if input_of(n, "model_field")[0] not in loaders]
            starts = {input_of(n, "model_field") for n in heads}
            # The chain is the run of loaders straight after the model source; a
            # lone run elsewhere on the path (after a model patch) is one too,
            # and so are several runs off the same node (a fork before any
            # loader).
            at_root = any(input_of(n, "model_field")[0] == anchor[0] for n in heads)
            if not at_root and len(starts) == 1:
                anchor = next(iter(starts))
            elif not at_root:
                raise LookupError(
                    "The LoRA loaders in this workflow do not form one chain "
                    "between the model and the sampler, so there is no single "
                    "order to edit. Change them in ComfyUI."
                )
        model_source = link_of(anchor)
        fork = anchor
        by_node = readers_by_node(anchor)
        if len(by_node) == 1:
            trunk = run_from(by_node)
            if trunk:
                fork = (trunk[-1], loaders[trunk[-1]]["model_out"])
                by_node = readers_by_node(fork)
        if len(readers.get(fork, [])) > 1:
            # A lane per loader run off the fork, and one per sampler for the
            # readers that are not loaders: a guider and a scheduler reading
            # the same model are one pass (SamplerCustomAdvanced's), while a
            # base and a hires sampler reading it straight are two. A node
            # other than a sampler taking several models (a switch picking the
            # model with or without a LoRA, a merge) is a lane per input it
            # reads the fork on, whatever its other inputs read, so emptying
            # one side keeps it a side of its own.
            plain: dict[tuple, set[tuple]] = {}
            model_inputs: dict[str, int] = {}
            for link in links:
                if link["type"] == "MODEL":
                    model_inputs[link["node_id"]] = (
                        model_inputs.get(link["node_id"], 0) + 1
                    )
            for node_id, reads in by_node.items():
                order = run_from({node_id: reads})
                if not order:
                    sampler = _pass_of(graph, links, [node_id])["node_id"]
                    split = model_inputs.get(node_id, 0) > 1 and not _samples(
                        graph[node_id].get("class_type")
                    )
                    for link in reads:
                        key = (sampler, (node_id, link["field"]) if split else None)
                        plain.setdefault(key, set()).add((node_id, link["field"]))
                    continue
                lanes.append(
                    {"source": None, "start": fork, "order": order, "own": None}
                )
            for own in plain.values():
                lanes.append({"source": None, "start": fork, "order": [], "own": own})
            if len(lanes) < 2:
                lanes = []

    members = set(trunk) | {n for lane in lanes for n in lane["order"]}
    off_chain = sorted(set(loaders) - members, key=_node_order_key)
    if off_chain:
        logger.info(
            "LoRA loaders %s are past the chain's end, so they are left as "
            "ordinary nodes rather than edited.",
            off_chain,
        )

    def clip_run(order: list[str]) -> list[str]:
        """The loaders of *order* carrying a CLIP, checked to pass it in order."""
        carriers = [n for n in order if loaders[n]["clip_field"] is not None]
        if not carriers:
            return []
        subset = {n: loaders[n] for n in carriers}
        heads = [n for n in carriers if input_of(n, "clip_field")[0] not in subset]
        walked = (
            _walk_chain(heads[0], subset, readers, "clip_field", "clip_out")
            if len(heads) == 1
            else []
        )
        if walked != carriers:
            raise LookupError(
                "The model and the CLIP pass through this workflow's LoRA loaders "
                "in different orders, so moving one would reorder only half of "
                "it. Change the chain in ComfyUI."
            )
        return carriers

    model_readers = {link["node_id"] for link in links if link["type"] == "MODEL"}

    def refuse_cycle(source: dict | None) -> None:
        # A loader would feed a node its own CLIP input comes through: a cycle
        # ComfyUI refuses, after the run is queued.
        if source is not None and source["node_id"] in model_readers:
            raise LookupError(
                f"#{source['node_id']} {source['class_type']} hands out "
                "this workflow's CLIP and reads its model, so a LoRA loader cannot "
                "sit in front of both. Change the chain in ComfyUI."
            )

    trunk_clip = clip_run(trunk)
    if trunk_clip:
        clip_source = link_of(input_of(trunk_clip[0], "clip_field"))
        clip_end = (trunk_clip[-1], loaders[trunk_clip[-1]]["clip_out"])
    else:
        if model_source is None:
            # A model per pass may come with a text encoder per pass (SDXL's
            # base and refiner checkpoints). Each lane then starts its CLIP
            # where its own loaders read it; one shared source is only the
            # fallback for a lane that has none.
            clip_roots = _sources(links, "CLIP")
            clip_source = (
                link_of((str(clip_roots[0][0]), clip_roots[0][1]))
                if len(clip_roots) == 1
                else None
            )
        else:
            clip_source = _source_of(graph, links, "CLIP")
        refuse_cycle(clip_source)
        clip_end = (
            (str(clip_source["node_id"]), clip_source["output"])
            if clip_source is not None
            else None
        )

    def sinks_of(end: tuple | None, own: set[str] | None = None) -> list[dict]:
        return [
            {key: link[key] for key in ("node_id", "class_type", "field", "type")}
            for link in (readers.get(end, []) if end is not None else [])
            if link["node_id"] not in members
            and (own is None or (link["node_id"], link["field"]) in own)
        ]

    def in_order(sinks: list[dict]) -> list[dict]:
        return sorted(
            sinks,
            key=lambda s: (
                s["type"] != "MODEL",
                _node_order_key(s["node_id"]),
                s["field"],
            ),
        )

    model_end = (trunk[-1], loaders[trunk[-1]]["model_out"]) if trunk else fork
    sinks = in_order((sinks_of(model_end) if not lanes else []) + sinks_of(clip_end))
    notes: list[str] = []
    claimed: set[str] = set()

    def note_for(end: str, end_sinks: list[dict]) -> None:
        past = [
            n
            for n in off_chain
            if n not in claimed and n in _model_downstream(links, end)
        ]
        claimed.update(past)
        note = _branch_note(graph, end, past, end_sinks)
        if note:
            notes.append(note)

    read_lanes: list[dict] = []
    for lane in lanes:
        order = lane["order"]
        carriers = clip_run(order)
        lane_clip = clip_end
        if carriers and lane["source"] is not None:
            lane_clip = input_of(carriers[0], "clip_field")
            refuse_cycle(link_of(lane_clip))
        elif lane["source"] is not None:
            # No CLIP loader on this side: a checkpoint handing out the lane's
            # model hands out its CLIP too, and that is where one starts.
            own = [
                (str(node_id), output)
                for node_id, output in _sources(links, "CLIP")
                if str(node_id) == lane["source"]["node_id"]
            ]
            if len(own) == 1:
                lane_clip = own[0]
        if carriers and input_of(carriers[0], "clip_field") != lane_clip:
            raise LookupError(
                "The LoRAs on one side of this workflow's fork take their CLIP "
                "from somewhere other than the chain they branch off, so "
                "PixlStash cannot tell where a moved loader's CLIP should come "
                "from. Change them in ComfyUI."
            )
        end = (order[-1], loaders[order[-1]]["model_out"]) if order else lane["start"]
        lane_sinks = in_order(
            sinks_of(end, None if order else lane["own"])
            + (
                sinks_of((carriers[-1], loaders[carriers[-1]]["clip_out"]))
                if carriers
                else []
            )
        )
        starts = [s["node_id"] for s in lane_sinks if s["type"] == "MODEL"] or [end[0]]
        read_lanes.append(
            {
                "source": lane["source"],
                # Where a lane with a model of its own starts its CLIP; a lane
                # off the trunk starts at the trunk's CLIP end, wherever the
                # edit leaves it.
                "clip_source": link_of(lane_clip) if lane_clip is not None else None,
                "pass": _pass_of(graph, links, starts),
                "loaders": [loaders[n] for n in order],
                "sinks": lane_sinks,
                "sink_summary": _sink_summary(lane_sinks),
            }
        )
        note_for(
            order[-1]
            if order
            else min(
                {n for n, _ in lane["own"] or ()} or {end[0]}, key=_node_order_key
            ),
            lane_sinks,
        )
    if not lanes and off_chain:
        note_for(model_end[0], sinks)
    named = [lane["pass"]["node_id"] for lane in read_lanes]
    for lane in read_lanes:
        if named.count(lane["pass"]["node_id"]) > 1:
            # Branches that meet again (a switch, a model merge, two models into
            # one sampler) share a sampler, so "KSampler #3 only" would name
            # both sides alike. Each is named by the input it meets the others
            # at instead: edits address lanes by position, never by this name.
            # The pass still points at the sampler; only its name changes.
            meeting = _meeting_of(graph, lane["sinks"])
            if meeting:
                lane["pass"] = {**lane["pass"], "title": meeting}
    # "In the order ComfyUI runs them" as near as ids say it: the base sampler
    # is normally the lower id.
    # Lanes meeting at one node keep the order of their names (input2 before
    # input10), so the same graph always lists them alike.
    read_lanes.sort(
        key=lambda lane: (
            _node_order_key(lane["pass"]["node_id"]),
            [
                int(part) if part.isdigit() else part
                for part in re.split(r"(\d+)", lane["pass"].get("title") or "")
            ],
        )
    )
    return {
        "model_source": model_source,
        "clip_source": clip_source,
        "loaders": [loaders[n] for n in trunk],
        "sinks": sinks,
        "sink_summary": _sink_summary(sinks),
        "lanes": read_lanes,
        "branch_note": " ".join(notes) or None,
    }


def _branch_note(
    graph: dict, end: str, off_chain: list[str], sinks: list[dict]
) -> str | None:
    """Why a chain stops at *end*, when loaders lie past it.

    Said rather than left for the owner to puzzle over: the list shows fewer
    loaders than the workflow has, and the reason is either a node that is not
    a loader in between, or a further branch - the model goes several ways
    from *end*, so a LoRA added there reaches every one of them, while one
    past the branch reaches only its own side.
    """
    if not off_chain:
        return None
    readers = [sink for sink in sinks if sink["type"] == "MODEL"]
    named, count = _readers_named(readers, rail=False)
    past = " and ".join(
        f"#{n} {graph[n].get('class_type')}" for n in off_chain if n in graph
    )
    one = len(off_chain) == 1
    if count < 2:
        return (
            f"{past} {'is' if one else 'are'} further along the model path, "
            f"past #{end} {graph[end].get('class_type')}, so "
            f"{'it is' if one else 'they are'} left as "
            f"{'it is' if one else 'they are'}; change {'it' if one else 'them'} "
            "in ComfyUI."
        )
    return (
        f"The chain stops at #{end} {graph[end].get('class_type')}, because its "
        f"model goes {count} ways from there ({named}). A LoRA added here reaches "
        f"all of them. {past} {'is' if one else 'are'} past the branch and "
        f"{'reaches' if one else 'reach'} only {'its' if one else 'their'} own "
        f"side, so {'it is' if one else 'they are'} left as "
        f"{'it is' if one else 'they are'}; change {'it' if one else 'them'} in "
        "ComfyUI."
    )


def read_lora_chain_untyped(
    prompt_graph: dict, object_info: dict | None = None
) -> dict:
    """The loaders as a best-effort list, for a chain that cannot be edited.

    Follows each loader's ``model`` input by NAME, which is the guess
    :func:`read_lora_chain` exists not to make - so this is only ever shown
    read-only, beside the sentence saying why it could not be edited. Every
    LoRA slot is listed, a stacker's numbered ones included: a list that left
    one out would be the silent drop #1478 is about.

    With *object_info* (ComfyUI answered, and the chain was refused for its
    shape) the two ends are read typed as well, best effort: the model source
    when no loader named one, and the nodes reading the chain's end, so the
    read-only view names what the chain runs between.

    Returns:
        The shape :func:`read_lora_chain` returns, with ``clip_source`` ``None``,
        and no sinks or summary unless *object_info* could type them.
    """
    graph = prompt_graph or {}
    slots: dict[str, list[dict]] = {}
    for raw_id, node in graph.items():
        if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
            continue
        found = detect_lora_targets({str(raw_id): node})
        if found:
            slots[str(raw_id)] = [
                {**slot, "name": lora_display_name(slot["value"])} for slot in found
            ]

    def upstream(node_id: str) -> str | None:
        link = graph[node_id]["inputs"].get("model")
        return str(link[0]) if is_link(link) else None

    followers: dict[str | None, list[str]] = {}
    for node_id in sorted(slots, key=_node_order_key):
        up = upstream(node_id)
        followers.setdefault(up if up in slots else None, []).append(node_id)
    order: list[str] = []
    pending = list(reversed(followers.get(None, [])))
    while pending:
        node_id = pending.pop()
        if node_id in order:
            continue
        order.append(node_id)
        pending.extend(reversed(followers.get(node_id, [])))
    # A cycle of loaders reading each other has no head; they are still listed.
    order += [n for n in sorted(slots, key=_node_order_key) if n not in order]
    # Only the loaders ON the model path say where it runs: a LoRA slot on a
    # node that takes no model (a prompt builder) is listed, but is no end.
    on_path = [n for n in order if is_link(graph[n]["inputs"].get("model"))]
    model_source = None
    if on_path:
        link = graph[on_path[0]]["inputs"].get("model")
        if is_link(link) and isinstance(graph.get(link[0]), dict):
            model_source = {
                "node_id": str(link[0]),
                "class_type": graph[link[0]].get("class_type"),
                "output": link[1],
            }
    sinks: list[dict] = []
    if object_info is not None:
        try:
            links = _model_links(graph, object_info)
            if model_source is None:
                model_source = _source_of(graph, links, "MODEL")
        except LookupError as exc:
            logger.info("The ends of a read-only LoRA chain cannot be typed: %s", exc)
            links = []
        # What the chain's end hands on: the last loader's outputs, or the model
        # source's own when there is no loader to follow.
        end = on_path[-1] if on_path else (model_source or {}).get("node_id")
        sinks = sorted(
            (
                {key: link[key] for key in ("node_id", "class_type", "field", "type")}
                for link in links
                if str(link["source"][0]) == str(end)
                and link["type"] in ("MODEL", "CLIP")
                and link["node_id"] not in slots
            ),
            key=lambda s: (
                s["type"] != "MODEL",
                _node_order_key(s["node_id"]),
                s["field"],
            ),
        )
    return {
        "model_source": model_source,
        "clip_source": None,
        "loaders": [slot for node_id in order for slot in slots[node_id]],
        "sinks": sinks,
        "sink_summary": _sink_summary(sinks),
        "lanes": [],
    }


def _strength_text(value: Any) -> str:
    return f"{float(value):.2f}"


def _strength_update(node_id: str, inputs: dict, strength: float) -> tuple[dict, Any]:
    """The widgets a new strength writes on an existing loader, and the old one.

    ``strength_clip`` follows only when it equalled ``strength_model``: a loader
    whose two strengths were set apart was set apart on purpose.

    Raises:
        LookupError: The loader has no strength widget, or takes it from a link.
    """
    widget = next((w for w in ("strength_model", "strength") if w in inputs), None)
    if widget is None:
        raise LookupError(f"Loader #{node_id} has no strength PixlStash can set.")
    old = inputs[widget]
    if isinstance(old, bool) or not isinstance(old, (int, float)):
        raise LookupError(
            f"Loader #{node_id} takes its strength from another node, so it "
            "cannot be set here."
        )
    if float(old) == strength:
        return {}, old
    fields = {widget: strength}
    clip = inputs.get("strength_clip")
    if (
        widget == "strength_model"
        and isinstance(clip, (int, float))
        and not isinstance(clip, bool)
        and float(clip) == float(old)
    ):
        fields["strength_clip"] = strength
    return fields, old


def _longest_increasing(values: list[int]) -> set[int]:
    """Indices of one longest strictly increasing subsequence of *values*."""
    best: list[list[int]] = []
    for i, value in enumerate(values):
        chain = [i]
        for j in range(i):
            if values[j] < value and len(best[j]) + 1 > len(chain):
                chain = best[j] + [i]
        best.append(chain)
    return set(max(best, key=len)) if best else set()


def _move_changes(old: list[str], new: list[str], names: dict) -> list[dict]:
    """How the surviving loaders moved, in graph terms (``#22 and #31 swapped``)."""
    survivors = [n for n in new if n in old]
    before = [n for n in old if n in survivors]
    if survivors == before:
        return []
    moved = [i for i in range(len(before)) if before[i] != survivors[i]]
    if len(moved) == 2:
        earlier, later = before[moved[0]], before[moved[1]]
        first = survivors[moved[0]]
        return [
            {
                "kind": "moved",
                "node_id": first,
                "text": (
                    f"#{earlier} and #{later} swapped: {names[first]} now applies first"
                ),
            }
        ]
    kept = _longest_increasing([before.index(n) for n in survivors])
    changes = []
    for index, node_id in enumerate(survivors):
        if index in kept:
            continue
        position = new.index(node_id)
        where = (
            "now applies first"
            if position == 0
            else f"now applies after #{new[position - 1]} {names[new[position - 1]]}"
        )
        changes.append(
            {
                "kind": "moved",
                "node_id": node_id,
                "text": f"#{node_id} {names[node_id]} moved: {where}",
            }
        )
    return changes


def _rewired_change(sinks: list[dict]) -> dict | None:
    """``#7 KSampler and 2 text encoders rewired``, or ``None`` for no reader."""
    if not sinks:
        return None
    joined, _count = _readers_named(sinks, rail=False)
    return {
        "kind": "rewired",
        "node_id": sinks[0]["node_id"],
        "text": f"{joined} rewired",
    }


def _wire_segment(
    work: dict | None,
    order: list[str],
    wiring: dict,
    model_link: list | None,
    clip_link: list | None,
) -> tuple[list | None, list | None]:
    """Chain *order* one loader after another from the two links; the ends.

    Each loader reads the one before it (*model_link* / *clip_link* for the
    first), and the answer is what the last hands on. With *work* ``None``
    nothing is written, which is how the planner asks where a segment ends.
    """
    for node_id in order:
        wire = wiring[node_id]
        if work is not None:
            inputs = work[node_id]["inputs"]
            inputs[wire["model_field"]] = list(model_link)
            if wire["clip_field"]:
                inputs[wire["clip_field"]] = list(clip_link)
        model_link = [node_id, wire["model_out"]]
        if wire["clip_field"]:
            clip_link = [node_id, wire["clip_out"]]
    return model_link, clip_link


def plan_lora_chain(
    prompt_graph: dict,
    chain: dict,
    entries: list[dict],
    object_info: dict,
    lanes: list[list[dict]] | None = None,
) -> dict:
    """Validate the chain the owner left and say what it changes, writing nothing.

    Every refusal is found here, before :func:`apply_lora_chain` touches the
    graph: a half-rewired graph is worse than a refusal.

    Args:
        prompt_graph: The graph *chain* was read from.
        chain: :func:`read_lora_chain`'s answer for it.
        entries: The trunk in apply order. ``{"node_id": str, "strength":
            float | None}`` keeps an existing loader (moved and re-weighted as
            it lands); ``{"node_id": None, "adapter": {"sha256", "filenames"},
            "strength": float | None, "name": str | None}`` adds one.
        object_info: The map *chain* was typed with.
        lanes: One list of entries per lane of *chain*, in its order, shaped
            like *entries*. An existing loader may land in any segment, which
            is how one crosses the fork. ``None`` keeps every lane as read.
            An existing loader missing from every list is deleted.

    Returns:
        The plan :func:`apply_lora_chain` carries out, with ``changes`` - the
        owner-facing list, empty when nothing would change.

    Raises:
        LookupError: An unknown or repeated loader, a strength that cannot be
            written, a new LoRA no loader on this ComfyUI can carry, lanes
            that do not match the chain's, or a trunk loader in a workflow
            whose models have no shared stretch.
    """
    graph = prompt_graph or {}
    read_lanes = chain.get("lanes") or []
    if lanes is None:
        # Every pass as read, less any loader *entries* already moved into the
        # trunk: that is a crossing, not a loader listed twice.
        listed = {str(e["node_id"]) for e in entries if e.get("node_id") is not None}
        lanes = [
            [
                {"node_id": loader["node_id"]}
                for loader in lane["loaders"]
                if loader["node_id"] not in listed
            ]
            for lane in read_lanes
        ]
    if len(lanes) != len(read_lanes):
        raise LookupError(
            f"This workflow's model goes {len(read_lanes) or 1} "
            f"{'way' if len(read_lanes) < 2 else 'ways'}, and the edit names "
            f"{len(lanes)} passes. Open Edit LoRAs again."
        )
    if chain.get("model_source") is None and entries:
        raise LookupError(
            "This workflow loads a model for each pass, so no LoRA can go before "
            "them all. Add it to one pass."
        )
    everyone = "both passes" if len(read_lanes) == 2 else "every pass"
    segments = [
        {
            "entries": entries,
            "old": [loader["node_id"] for loader in chain["loaders"]],
            "with_clip": chain.get("clip_source") is not None,
            "clip_read": any(s["type"] == "CLIP" for s in chain["sinks"]),
            "label": everyone,
        }
    ] + [
        {
            "entries": lane_entries,
            "old": [loader["node_id"] for loader in lane["loaders"]],
            # A new loader in a lane carries a CLIP only where something in
            # that lane reads one; elsewhere its CLIP half would reach nothing.
            "with_clip": any(s["type"] == "CLIP" for s in lane["sinks"]),
            "clip_read": any(s["type"] == "CLIP" for s in lane["sinks"]),
            # Who a CLIP half there reaches, said in the change: those text
            # encoders may well feed every pass, so "only" is the model's.
            "clip_names": _readers_named(
                [s for s in lane["sinks"] if s["type"] == "CLIP"], rail=False
            )[0],
            "label": pass_label(lane),
        }
        for lane_entries, lane in zip(lanes, read_lanes)
    ]
    loaders = {
        loader["node_id"]: loader
        for segment_loaders in [chain["loaders"]]
        + [lane["loaders"] for lane in read_lanes]
        for loader in segment_loaders
    }
    home = {
        node_id: index
        for index, segment in enumerate(segments)
        for node_id in segment["old"]
    }
    names = {node_id: loader["name"] for node_id, loader in loaders.items()}
    wiring = {
        node_id: {
            key: loader[key]
            for key in ("model_field", "clip_field", "model_out", "clip_out")
        }
        for node_id, loader in loaders.items()
    }
    next_id = max((int(k) for k in graph if str(k).isdigit()), default=0) + 1
    placed: set[str] = set()
    added: dict[str, dict] = {}
    widgets: dict[str, dict] = {}
    added_changes: list[dict] = []
    move_changes: list[dict] = []
    strength_changes: list[dict] = []
    for index, segment in enumerate(segments):
        order: list[str] = []
        segment["order"] = order
        for entry in segment["entries"]:
            node_id = entry.get("node_id")
            strength = entry.get("strength")
            if node_id is not None:
                node_id = str(node_id)
                if node_id not in loaders:
                    raise LookupError(f"This workflow has no LoRA loader #{node_id}.")
                if node_id in placed:
                    raise LookupError(
                        f"Loader #{node_id} is listed twice, and one loader can "
                        "only sit in one place in the chain."
                    )
                placed.add(node_id)
                order.append(node_id)
                if home[node_id] != index:
                    move_changes.append(
                        _crossed_change(node_id, names[node_id], segment, index, wiring)
                    )
                if strength is None:
                    continue
                fields, old = _strength_update(
                    node_id, graph[node_id]["inputs"], float(strength)
                )
                if fields:
                    widgets[node_id] = fields
                    strength_changes.append(
                        {
                            "kind": "strength",
                            "node_id": node_id,
                            "text": (
                                f"#{node_id} {names[node_id]} from "
                                f"{_strength_text(old)} to {_strength_text(strength)}"
                            ),
                        }
                    )
                continue
            adapter = entry.get("adapter")
            if not adapter:
                raise LookupError("A new loader needs a LoRA from your model shelf.")
            with_clip = segment["with_clip"]
            loader_class, field, value = _inserted_loader(
                adapter, object_info, with_clip
            )
            spec = object_info.get(loader_class) or {}
            outputs = spec.get("output") if isinstance(spec.get("output"), list) else []
            model_field = _input_of_type(spec, "MODEL")
            clip_field = _input_of_type(spec, "CLIP") if with_clip else None
            for kind, wire in (("MODEL", model_field), ("CLIP", clip_field))[
                : 2 if with_clip else 1
            ]:
                if wire is None or kind not in outputs:
                    raise LookupError(
                        f"{loader_class} in this ComfyUI does not take and hand on "
                        f"a {kind}, so PixlStash cannot wire it in."
                    )
            inputs = _widget_defaults(spec)
            inputs[field] = value
            if strength is not None:
                for widget in ("strength_model", "strength_clip", "strength"):
                    if widget in inputs:
                        inputs[widget] = float(strength)
            shown = inputs.get("strength_model", inputs.get("strength", 1.0))
            node_id = str(next_id)
            next_id += 1
            added[node_id] = {
                "class_type": loader_class,
                "inputs": inputs,
                "_meta": {"title": "LoRA (added by PixlStash)"},
            }
            wiring[node_id] = {
                "model_field": model_field,
                "clip_field": clip_field,
                "model_out": outputs.index("MODEL"),
                "clip_out": outputs.index("CLIP") if clip_field else None,
            }
            names[node_id] = entry.get("name") or lora_display_name(
                (adapter.get("filenames") or [adapter.get("sha256", "")])[-1]
            )
            order.append(node_id)
            where = ""
            if read_lanes and index == 0:
                where = f", before the fork: {everyone} get it"
            elif read_lanes and clip_field:
                where = (
                    f", its model on {segment['label']} only; its CLIP goes to "
                    f"{segment['clip_names']}"
                )
            elif read_lanes:
                where = (
                    f", on {segment['label']} only, as {loader_class}: nothing on "
                    "that side reads a CLIP, so it does not change the prompt"
                )
            added_changes.append(
                {
                    "kind": "added",
                    "node_id": node_id,
                    "text": (
                        f"A loader added for {names[node_id]} at "
                        f"{_strength_text(shown)}{where}"
                    ),
                }
            )
    deleted = [node_id for node_id in loaders if node_id not in placed]
    for segment in segments:
        move_changes += _move_changes(segment["old"], segment["order"], names)

    def moved_sinks(sinks: list[dict], model_end, clip_end) -> list[dict]:
        return [
            sink
            for sink in sinks
            if graph[sink["node_id"]]["inputs"].get(sink["field"])
            != (model_end if sink["type"] == "MODEL" else clip_end)
        ]

    model = chain["model_source"]
    clip = chain.get("clip_source")
    model_end, clip_end = _wire_segment(
        None,
        segments[0]["order"],
        wiring,
        [model["node_id"], model["output"]] if model else None,
        [clip["node_id"], clip["output"]] if clip else None,
    )
    rewired = moved_sinks(chain["sinks"], model_end, clip_end)
    plan_lanes = []
    for segment, lane in zip(segments[1:], read_lanes):
        source = lane["source"]
        start = [source["node_id"], source["output"]] if source else model_end
        clip_start = _lane_clip_start(lane, clip_end)
        carrier = next((n for n in segment["order"] if wiring[n]["clip_field"]), None)
        if carrier is not None and clip_start is None:
            raise LookupError(
                f"#{carrier} {names[carrier]} carries a CLIP, and nothing on "
                f"{segment['label']}'s side hands one out for it to read. Change "
                "it in ComfyUI."
            )
        lane_model, lane_clip = _wire_segment(
            None, segment["order"], wiring, start, clip_start
        )
        rewired += moved_sinks(lane["sinks"], lane_model, lane_clip)
        plan_lanes.append(
            {
                "order": segment["order"],
                "source": source,
                "clip_source": lane.get("clip_source"),
                "sinks": lane["sinks"],
            }
        )

    changes = [
        {
            "kind": "deleted",
            "node_id": node_id,
            "text": f"Loader #{node_id} deleted: {names[node_id]}",
        }
        for node_id in deleted
    ]
    changes += added_changes
    changes += move_changes
    changes += strength_changes
    rewire = _rewired_change(rewired)
    if rewire is not None:
        changes.append(rewire)
    return {
        "order": segments[0]["order"],
        "lanes": plan_lanes,
        "added": added,
        "deleted": deleted,
        "widgets": widgets,
        "wiring": wiring,
        "model_source": model,
        "clip_source": clip,
        "sinks": chain["sinks"],
        "changes": changes,
    }


def _lane_clip_start(lane: dict, clip_end: list | None) -> list | None:
    """Where a lane's CLIP chain starts: its own source for a lane with a
    model of its own, the trunk's CLIP end (as the edit leaves it) otherwise."""
    if lane.get("source") is None:
        return clip_end
    clip = lane.get("clip_source")
    return [clip["node_id"], clip["output"]] if clip else None


def _crossed_change(
    node_id: str, name: str, segment: dict, index: int, wiring: dict
) -> dict:
    """``#12 detail moved to Hires pass only``: a loader taken across the fork."""
    if index == 0:
        text = f"#{node_id} {name} moved before the fork: {segment['label']} get it"
    else:
        text = f"#{node_id} {name} moved to {segment['label']} only"
        if wiring[node_id]["clip_field"] and not segment["clip_read"]:
            # Nothing on that side reads a CLIP, so the loader's text-encoder
            # half stops reaching any prompt. Said, because it changes pictures.
            text += "; nothing there reads its CLIP, so it no longer changes the prompt"
        elif wiring[node_id]["clip_field"]:
            text += f"; its CLIP goes to {segment['clip_names']}"
    return {"kind": "moved", "node_id": node_id, "text": text}


def apply_lora_chain(prompt_graph: dict, plan: dict, object_info: dict) -> None:
    """Carry out :func:`plan_lora_chain`'s plan on *prompt_graph*, whole or not at all.

    Deleted loaders go through :func:`bypass_node`, new ones are added under
    their planned ids, then every loader in the trunk reads the one before it
    (the anchor for the first), each lane chains the same way off the trunk's
    end (or off its own model), and every sink reads the end of its segment.
    Node ids survive a move, so a picture's recorded graph can still be read
    against the edited one. Worked on a copy and swapped in at the end, so a
    refusal part way leaves the graph as it was.

    Raises:
        LookupError: From :func:`bypass_node`, when a loader to delete cannot
            be taken out; the graph is then unchanged.
    """
    work = deepcopy(prompt_graph)
    for node_id in plan["deleted"]:
        bypass_node(work, node_id, object_info)
    for node_id, node in plan["added"].items():
        work[node_id] = deepcopy(node)
    wiring = plan["wiring"]

    def rewire(sinks: list[dict], model_end, clip_end) -> None:
        for sink in sinks:
            end = model_end if sink["type"] == "MODEL" else clip_end
            work[sink["node_id"]]["inputs"][sink["field"]] = list(end)

    model = plan["model_source"]
    clip = plan["clip_source"]
    model_end, clip_end = _wire_segment(
        work,
        plan["order"],
        wiring,
        [model["node_id"], model["output"]] if model else None,
        [clip["node_id"], clip["output"]] if clip else None,
    )
    for node_id, fields in plan["widgets"].items():
        work[node_id]["inputs"].update(fields)
    rewire(plan["sinks"], model_end, clip_end)
    for lane in plan.get("lanes") or []:
        source = lane["source"]
        start = [source["node_id"], source["output"]] if source else model_end
        lane_model, lane_clip = _wire_segment(
            work, lane["order"], wiring, start, _lane_clip_start(lane, clip_end)
        )
        rewire(lane["sinks"], lane_model, lane_clip)
    prompt_graph.clear()
    prompt_graph.update(work)


def format_prompt_rejection(body: Any) -> str | None:
    """Render ComfyUI's structured ``POST /prompt`` rejection as one sentence.

    This is the backstop pre-flight cannot replace: ComfyUI validates the graph
    itself and answers 400 with

    .. code-block:: json

        {"error": {"type": "prompt_outputs_failed_validation",
                   "message": "Prompt outputs failed validation", "details": ""},
         "node_errors": {"4": {"class_type": "CheckpointLoaderSimple",
                               "errors": [{"type": "value_not_in_list",
                                           "message": "Value not in list",
                                           "details": "ckpt_name: 'x' not in [...]"}]}}}

    ComfyUI also answers 200 when only SOME outputs validate, running those
    and listing the dropped ones in ``node_errors``; the run route renders that
    the same way, so the import can say why a run made nothing.

    Every field is treated as optional - a custom fork or a future version may
    omit any of them, and an unparseable body must degrade to ``None`` (the
    caller then falls back to the raw text) rather than raise.

    Args:
        body: The parsed JSON response body.

    Returns:
        A readable summary, or ``None`` when *body* is not that shape.
    """
    if not isinstance(body, dict):
        return None
    parts: list[str] = []

    error = body.get("error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("type")
        details = error.get("details")
        if message:
            parts.append(f"{message}{f' ({details})' if details else ''}")

    node_errors = body.get("node_errors")
    if isinstance(node_errors, dict):
        for node_id, node_error in node_errors.items():
            if not isinstance(node_error, dict):
                continue
            class_type = node_error.get("class_type") or "node"
            for entry in node_error.get("errors") or []:
                if not isinstance(entry, dict):
                    continue
                detail = (
                    entry.get("details") or entry.get("message") or entry.get("type")
                )
                if detail:
                    parts.append(f"{class_type} (node {node_id}): {detail}")

    return "; ".join(parts) if parts else None


def unchecked_preflight(error: str) -> dict:
    """Return a pre-flight result meaning "we could not check".

    Distinct from a *failed* pre-flight: the run is still allowed, because the
    only thing we actually know is that ComfyUI did not answer our question.

    Args:
        error: Human-readable reason, surfaced verbatim in the UI.
    """
    return {
        "ok": True,
        "checked": False,
        "error": error,
        "missing_node_classes": [],
        "missing_models": [],
        "unchecked_fields": 0,
        "unchecked_models": 0,
    }


def sanitize_prompt_graph(prompt_graph: dict) -> dict:
    """Return a submittable copy of *prompt_graph*.

    ComfyUI's own ``prompt`` chunk sometimes carries bookkeeping keys that are
    not nodes (``extra_pnginfo``-style leftovers, PixlStash's own
    ``pixlstash_*`` hints). ``POST /prompt`` iterates every top-level entry as a
    node, so a non-node value there is a hard failure. Drop anything that is not
    a ``{class_type, inputs}`` node.

    Args:
        prompt_graph: The extracted API-format graph.

    Returns:
        A deep copy containing only node entries.
    """
    clean: dict = {}
    for node_id, node in (prompt_graph or {}).items():
        if str(node_id).startswith("pixlstash_"):
            continue
        if not isinstance(node, dict) or not isinstance(node.get("class_type"), str):
            logger.debug(
                "Dropping non-node entry %r from embedded prompt graph.", node_id
            )
            continue
        clean[str(node_id)] = deepcopy(node)
    return clean
