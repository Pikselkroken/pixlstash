"""Utilities for extracting and interpreting ComfyUI workflow metadata
embedded in image files.

These functions mirror the extraction logic from the frontend's Lightbox
component and are used both in API endpoint responses and internally by the
picture tagger when building text embeddings from ComfyUI generation data.
"""

import json
import math
import re
from functools import lru_cache
from typing import Any

from pixlstash.pixl_logging import get_logger
from pixlstash.services.a1111_recipe import readable_prompt, reduce_a1111
from pixlstash.services.comfyui_recipe_service import (
    CONTROLNET_LOADER_DIGEST,
    PIXLSTASH_CONTROLNET_LOADER,
    PIXLSTASH_UPSCALE_MODEL_LOADER,
    SEED_PASSTHROUGH_CLASSES,
    UPSCALE_MODEL_LOADER_DIGEST,
    model_filename_fields,
)
from pixlstash.services.comfyui_ui_graph import _WIDGET_OVERRIDES, inline_subgraphs
from pixlstash.services.workflow_hash import (
    DIGEST_PREFIX_RE,
    IMAGE_EXTENSIONS,
    MODEL_EXTENSIONS,
    SHELF_ID_FIELD,
    is_link,
)

logger = get_logger(__name__)

# ── node type constants ───────────────────────────────────────────────────────

_CHECKPOINT_CLASSES = {
    "CheckpointLoaderSimple",
    "CheckpointLoader",
    "CheckpointLoaderNF4",
}
_UNET_CLASSES = {
    "UNETLoader",
    "UnetLoaderGGUF",
    "UNETLoaderGGUF",
}
_LORA_CLASSES = {
    "LoraLoader",
    "LoRALoader",
    "LoraLoaderModelOnly",
    "LoRALoaderModelOnly",
    "LoraLoaderGGUF",
}
# Nodes that have a named "positive" conditioning input connected to a sampler
_SAMPLER_CLASSES = {
    "KSampler",
    "KSamplerAdvanced",
    "CFGGuider",
    "SamplerCustom",
}
# The input a prompt node keeps its text in, first found: ``text`` on core's
# encoders, ``prompt`` on the edit and video ones, ``value`` on a primitive
# feeding one. One rule for the run, the bindings (#1832) and the recipe.
# ponytail: one field per node. An encoder with a field per model (SDXL's
# ``text_g``/``text_l``, Flux's ``clip_l``/``t5xxl``) has no place for a run's
# prompt, and the Run popup says so; write every field when that is wanted.
PROMPT_FIELDS = ("text", "prompt", "value")
# Where an encoder that makes both sides (``TextEncodeBooguEdit``) keeps the
# negative. Never ``PROMPT_FIELDS`` for it: that is its positive.
NEGATIVE_FIELDS = ("negative_prompt", "negative")
# Nodes whose output is zeroed conditioning: the prompt on their input is not
# what reaches the sampler. A model with no negative prompt is wired through
# one (its guider's negative takes the zeroed positive), so a walk up the
# negative side stops there and finds none. Shared with workflow_io and
# workflow_identity, which detect the same thing.
ZEROED_CONDITIONING_CLASSES = frozenset({"ConditioningZeroOut"})
# Nodes that join two conditionings into one. A recipe reads the prompt only
# where every branch carries the same one (:func:`_agreed_prompt`).
CONDITIONING_COMBINE_CLASSES = frozenset({"ConditioningCombine"})
# Nodes that carry a seed value
_SEED_CLASSES = {
    "KSampler",
    "KSamplerAdvanced",
    "SamplerCustom",
    "RandomNoise",
}
# Nodes that turn noise into a picture, whether the seed is on them or not.
_SAMPLING_CLASSES = (_SEED_CLASSES - {"RandomNoise"}) | {"SamplerCustomAdvanced"}
# Nodes a sampler's seed is wired in from: ComfyUI's, rgthree's, Easy-Use's.
_SEED_NODE_CLASSES = SEED_PASSTHROUGH_CLASSES | {"Seed (rgthree)", "easy seed"}
# Input field names that hold seed values
_SEED_FIELDS = ("seed", "noise_seed", "model.seed")
# The settings a recipe is read for. Named rather than "every scalar input",
# because a node also carries its wiring and its pack's own extras, and a
# settings block nobody can read is worse than a short one. Read from ANY node
# that names one, not from the sampler: the split-sampler graphs (the shipped
# Flux2-Klein templates among them) put the step count on a scheduler node, the
# sampler name on a `KSamplerSelect` and the CFG on a `CFGGuider`, so reading
# only the sampler reports one field out of five for PixlStash's own workflows.
# Typed, because the value's *kind* is not the field's type: `steps: "twenty"`
# and `sampler_name: 12345` are not settings, and reporting them puts a graph's
# author in charge of what a client's formatter is handed.
_SETTING_FIELDS = {
    "steps": int,
    "cfg": float,
    # Flux and its kin have no CFG and carry a guidance scale instead, so a
    # recipe block without it reports nothing for the setting that shaped the
    # picture.
    "guidance": float,
    "sampler_name": str,
    "scheduler": str,
    "denoise": float,
    # The design's Settings block draws a Size row ("832x1216"), which is two
    # settings written as one value.
    "width": int,
    "height": int,
}
# ComfyUI's custom-sampler nodes that are one sampler each. They have no
# `sampler_name` input: the class is the sampler, so a SamplerCustomAdvanced
# graph (MiniMax H3 Image's, with SamplerLCM) reported no sampler at all. Named
# as KSampler spells the same sampler.
_SAMPLER_NODE_NAMES = {
    "SamplerLCM": "lcm",
    "SamplerLCMUpscale": "lcm",
    "SamplerEulerAncestral": "euler_ancestral",
    "SamplerEulerAncestralCFGPP": "euler_ancestral_cfg_pp",
    "SamplerEulerCFGpp": "euler_cfg_pp",
    "SamplerLMS": "lms",
    "SamplerDPMAdaptative": "dpm_adaptive",
    "SamplerDPMPP_2M_SDE": "dpmpp_2m_sde",
    "SamplerDPMPP_2S_Ancestral": "dpmpp_2s_ancestral",
    "SamplerDPMPP_3M_SDE": "dpmpp_3m_sde",
    "SamplerDPMPP_SDE": "dpmpp_sde",
    "SamplerER_SDE": "er_sde",
    "SamplerSASolver": "sa_solver",
    "SamplerSEEDS2": "seeds_2",
}
# Nodes that carry a raw STRING value (positive-prompt primitive wired into
# subgraphs). Public because `services/workflow_export.py` needs the same list:
# a prompt sitting in one of these is a prompt, and it is the population that
# name-based prose detection cannot see.
PRIMITIVE_STRING_CLASSES = {
    "PrimitiveStringMultiline",
    "TextBox",
    "Textbox",
    "String Literal",
    "StringNode",
}

_MAX_FOLLOW_DEPTH = 8

# A prompt enhancer: a language model loaded as a CLIP rewrites the owner's
# words before the encoder reads them (MiniMax H3 Image's edit, Qwen-Image
# 2.1). By class_type, the input carrying the text each node hands on.
PROMPT_REWRITE_INPUTS = {
    "TextGenerate": "prompt",
    "TextGenerateV2": "prompt",
    "JsonExtractString": "json_string",
}
# ComfyUI's "If/Else Switch" and "Soft Switch": ``switch`` picks the side.
_SWITCH_CLASSES = frozenset({"ComfySwitchNode", "ComfySoftSwitchNode"})
# Nodes that put a text together from others.
_TEXT_BUILD_CLASSES = frozenset({"StringConcatenate", "StringReplace", "StringFormat"})
# Nodes that hand one text on, shown or tidied, and the input it comes in on.
_TEXT_HANDED_ON = {
    "PreviewAny": "source",
    "StringTrim": "string",
    "RegexReplace": "string",
    "CaseConverter": "string",
    "JsonExtractString": "json_string",
}

# The prompt of a node that turns words into a picture, or into a text, by
# itself. Under ``model.`` ComfyUI puts what the chosen model takes.
_OWN_PROMPT_FIELDS = ("prompt", "model.prompt")
_SYSTEM_PROMPT_FIELDS = ("system_prompt", "model.system_prompt")
# How the names of the paid nodes start that answer a prompt with a text.
_HOSTED_LANGUAGE_MODELS = (
    "ByteDanceSeedNode",
    "ClaudeNode",
    "GeminiNode",
    "OpenAIChatNode",
    "OpenRouterLLMNode",
    "TencentHyNode",
)

# String values in widgets_values that are control tokens, not prompt text.
_TEXT_CONTROL_VALUES = frozenset(
    {
        "randomize",
        "increment",
        "decrement",
        "fixed",
        "enable",
        "disable",
    }
)


# ── UI-format helpers ─────────────────────────────────────────────────────────


def _build_ui_maps(workflow: dict) -> tuple[dict, dict]:
    """Return ``(node_map, link_map)`` for a UI-format workflow.

    ``node_map`` maps ``str(node_id) → node``.
    ``link_map`` maps ``str(link_id) → str(from_node_id)``.

    Top-level graphs encode links as arrays:
        ``[link_id, from_node_id, from_slot, to_node_id, to_slot, type_string]``
    Subgraph definitions encode links as dicts:
        ``{id, origin_id, origin_slot, target_id, target_slot, type}``
    Both formats are handled.
    """
    node_map = {str(n["id"]): n for n in (workflow.get("nodes") or []) if "id" in n}
    link_map: dict[str, str] = {}
    for link in workflow.get("links") or []:
        if isinstance(link, list) and len(link) >= 3:
            # Top-level array format: [link_id, from_node_id, from_slot, ...]
            link_map[str(link[0])] = str(link[1])
        elif isinstance(link, dict) and "id" in link and "origin_id" in link:
            # Subgraph dict format: {id, origin_id, origin_slot, target_id, ...}
            link_map[str(link["id"])] = str(link["origin_id"])
    return node_map, link_map


def _iter_ui_graphs(workflow: dict):
    """Yield every graph dict (top-level + subgraphs) in a UI-format workflow.

    ComfyUI v0.4+ stores reusable subgraph definitions under
    ``workflow["definitions"]["subgraphs"]``, each of which has its own
    ``nodes`` and ``links`` arrays with the same schema as the top-level graph.

    **Read with the instances expanded** (``inline_subgraphs``), so a widget
    inside a subgraph reads the value its instance supplies rather than the
    definition's own, which is only a default: a template's loader keeps the
    file it shipped with there while the instance names the one that runs.
    Where expanding refuses, the definitions are read as stored, and said.
    """
    flat, problems = inline_subgraphs(workflow)
    if flat is not None:
        yield flat
        return
    logger.info(
        "Subgraphs read as defined, not as their instances set them: %s",
        "; ".join(problems),
    )
    yield workflow
    for sg in (workflow.get("definitions") or {}).get("subgraphs") or []:
        if isinstance(sg, dict) and "nodes" in sg:
            yield sg


def _get_widget_value_ui(node: dict, input_name: str) -> Any:
    """Return the widget value for a named input in a UI-format node.

    Widget inputs consume positional slots from ``node["widgets_values"]``
    in the order they appear in ``node["inputs"]``, skipping non-widget inputs.
    Even when a widget input is overridden by an external link at runtime,
    the ``widgets_values`` slot still holds the last static/default value,
    which is useful for embedding purposes. A value an expanded subgraph's
    instance supplies (``_iter_ui_graphs``) wins over that slot.
    """
    overrides = node.get(_WIDGET_OVERRIDES) or {}
    if input_name in overrides:
        return overrides[input_name]
    widgets_values = node.get("widgets_values") or []
    widget_index = 0
    for inp in node.get("inputs") or []:
        if inp.get("name") == input_name:
            if "widget" in inp and widget_index < len(widgets_values):
                return widgets_values[widget_index]
            return None
        if "widget" in inp:
            widget_index += 1
    return None


def _extract_text_from_node_ui(node: dict | None) -> str | None:
    """Extract a prompt string from any node that produces a STRING output.

    Handles simple text nodes (Text Multiline, Textbox, PrimitiveStringMultiline)
    and custom nodes (e.g. LoRACharacterPromptBuilder) where the prompt is the
    longest non-trivial string in ``widgets_values``.
    """
    if not isinstance(node, dict):
        return None
    # Try named widget inputs first (covers standard text nodes)
    for field in ("text", "value", "string"):
        val = _get_widget_value_ui(node, field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    # Fallback: longest non-trivial string in widgets_values (covers custom nodes)
    wv = node.get("widgets_values") or []
    candidates = [
        v
        for v in wv
        if isinstance(v, str)
        and v.strip()
        and v.strip().lower() not in _TEXT_CONTROL_VALUES
    ]
    if candidates:
        return max(candidates, key=len).strip()
    return None


def _is_conditioning_input(name: Any) -> bool:
    return name in ("positive", "negative") or "conditioning" in str(name)


def _guider_prompt_inputs(class_type: str) -> tuple[str, ...]:
    """The inputs a sampler or guider takes its positive prompt on.

    ``BasicGuider`` has one, unnamed; the same reading as
    ``workflow_io._prompt_inputs``.
    """
    if class_type.endswith("Guider"):
        return ("positive", "conditioning")
    return ("positive",) if class_type in _SAMPLER_CLASSES else ()


def _encodes_text_ui(node: dict) -> bool:
    """Whether a UI-format node makes conditioning out of text.

    The rule ``workflow_io`` detects a run's prompt nodes by: a ``TextEncode``
    class, or a node that takes CLIP and no conditioning, so makes the
    conditioning itself (``MiniMaxH3ImageToVideo``).
    """
    if "TextEncode" in str(node.get("type") or ""):
        return True
    kinds = {inp.get("type") for inp in node.get("inputs") or []}
    return "CLIP" in kinds and "CONDITIONING" not in kinds


def _follow_positive_ui(
    node_id: str,
    node_map: dict,
    link_map: dict,
    depth: int = 0,
) -> str | None:
    """Walk upstream conditioning links until a CLIPTextEncode node is found.

    Returns its text widget value, or ``None`` if the chain cannot be resolved.
    """
    if depth > _MAX_FOLLOW_DEPTH:
        return None
    node = node_map.get(str(node_id))
    if not isinstance(node, dict):
        return None
    if _encodes_text_ui(node):
        for field in PROMPT_FIELDS:
            text = _get_widget_value_ui(node, field)
            if isinstance(text, str) and text.strip():
                return text.strip()
        # text may be fed by an external STRING link - follow it
        for inp in node.get("inputs") or []:
            if inp.get("name") in PROMPT_FIELDS and inp.get("link") is not None:
                src_id = link_map.get(str(inp["link"]))
                if src_id:
                    return _extract_text_from_node_ui(node_map.get(src_id))
        # text sits in widgets_values[0] without being declared in inputs[]
        return _extract_text_from_node_ui(node)
    # Follow any CONDITIONING-type input upstream (skips non-conditioning inputs)
    if node.get("type") in CONDITIONING_COMBINE_CLASSES:
        branches = []
        for inp in node.get("inputs") or []:
            if inp.get("type") != "CONDITIONING":
                continue
            upstream_id = link_map.get(str(inp.get("link")))
            branches.append(
                _follow_positive_ui(upstream_id, node_map, link_map, depth + 1)
                if upstream_id
                else None
            )
        return _agreed_prompt(branches)
    for inp in node.get("inputs") or []:
        if inp.get("type") == "CONDITIONING" and inp.get("link") is not None:
            upstream_id = link_map.get(str(inp["link"]))
            if upstream_id:
                result = _follow_positive_ui(upstream_id, node_map, link_map, depth + 1)
                if result is not None:
                    return result
    return None


def _agreed_prompt(prompts: list[str | None]) -> str | None:
    """The prompt every branch of a combine carries, or ``None``.

    A combine of two prompts that disagree is no single prompt, and a branch
    that resolves to nothing leaves the whole unknown. Never one branch's
    text picked over another's.
    """
    if prompts and all(p is not None for p in prompts) and len(set(prompts)) == 1:
        return prompts[0]
    return None


def _seed_ui(node: dict) -> tuple[int, bool] | None:
    """The seed a UI-format sampler holds, and whether it adds noise with it."""
    adds_noise = _get_widget_value_ui(node, "add_noise")
    seeds = [_get_widget_value_ui(node, field) for field in _SEED_FIELDS]
    wv = node.get("widgets_values") or []
    if node.get("type") in ("KSamplerAdvanced", "SamplerCustom") and len(wv) >= 2:
        # Not all declared in inputs[]; layout: [add_noise, noise_seed, ...]
        adds_noise = wv[0] if adds_noise is None else adds_noise
        seeds.append(wv[1])
    for seed in seeds:
        if isinstance(seed, int) and not isinstance(seed, bool):
            return seed, adds_noise not in ("disable", False)
    return None


def _picture_seed_ui(seeds: list[tuple[int, bool] | None]) -> int | None:
    """The seed a picture was made with, of what its samplers hold.

    The first sampler that adds noise: a model in two halves (Wan 2.2) runs two
    samplers, and the second one goes on from the first one's latent with a
    seed that stands at 0. Without one that adds noise, the first there is.
    """
    held = [found for found in seeds if found is not None]
    adding = [found for found in held if found[1]]
    return next((seed for seed, _ in adding or held), None)


def _extract_generation_info_ui(workflow: dict) -> dict:
    """Extract models, LoRAs, and positive prompt from a UI-format workflow.

    UI format stores widget values positionally in ``node["widgets_values"]``
    and connections as a separate ``links`` array.  Subgraph definitions in
    ``workflow["definitions"]["subgraphs"]`` are traversed recursively.
    """
    models: list[str] = []
    loras: list[str] = []
    positive_prompt: str | None = None
    seeds: list[tuple[int, bool] | None] = []
    decoder_seeds: list[tuple[int, bool] | None] = []

    for graph in _iter_ui_graphs(workflow):
        node_map, link_map = _build_ui_maps(graph)

        for node in graph.get("nodes") or []:
            node_type = node.get("type", "")
            # mode 2 = muted/never, mode 4 = bypassed - skip both
            if node.get("mode", 0) not in (0, None):
                continue

            if node_type in _CHECKPOINT_CLASSES:
                name = _get_widget_value_ui(node, "ckpt_name")
                if name is None:  # widget not declared in inputs[]; use slot 0
                    wv = node.get("widgets_values") or []
                    name = wv[0] if wv and isinstance(wv[0], str) else None
                if isinstance(name, str) and name:
                    models.append(name)

            elif node_type in _UNET_CLASSES:
                name = _get_widget_value_ui(node, "unet_name")
                if name is None:  # widget not declared in inputs[]; use slot 0
                    wv = node.get("widgets_values") or []
                    name = wv[0] if wv and isinstance(wv[0], str) else None
                if isinstance(name, str) and name:
                    models.append(name)

            elif node_type in _LORA_CLASSES:
                name = _get_widget_value_ui(node, "lora_name")
                if name is None:  # widget not declared in inputs[]; use slot 0
                    wv = node.get("widgets_values") or []
                    name = wv[0] if wv and isinstance(wv[0], str) else None
                if isinstance(name, str) and name:
                    loras.append(name)

            elif _guider_prompt_inputs(node_type):
                if positive_prompt is None:
                    for inp in node.get("inputs") or []:
                        if (
                            inp.get("name") in _guider_prompt_inputs(node_type)
                            and inp.get("link") is not None
                        ):
                            upstream_id = link_map.get(str(inp["link"]))
                            if upstream_id:
                                positive_prompt = _follow_positive_ui(
                                    upstream_id, node_map, link_map
                                )
                            break

            if node_type in _SEED_CLASSES:
                # Nodes are not in the order they run in here, and a decoder has
                # a SamplerCustom of its own behind the picture's KSampler.
                late = node_type == "SamplerCustom"
                (decoder_seeds if late else seeds).append(_seed_ui(node))

    # Fallback: if no prompt was found via the conditioning chain (e.g. the text
    # lives in a top-level PrimitiveStringMultiline wired into a subgraph), scan
    # all graphs for connected primitive string nodes and use the first one found.
    if positive_prompt is None:
        for graph in _iter_ui_graphs(workflow):
            for node in graph.get("nodes") or []:
                if node.get("type") not in PRIMITIVE_STRING_CLASSES:
                    continue
                # Only consider nodes that have at least one outgoing link (are wired up)
                has_link = any(out.get("links") for out in (node.get("outputs") or []))
                if not has_link:
                    continue
                text = _extract_text_from_node_ui(node)
                if text:
                    positive_prompt = text
                    break
            if positive_prompt is not None:
                break

    return {
        "models": models,
        "loras": loras,
        "positive_prompt": positive_prompt,
        "seed": _picture_seed_ui(seeds + decoder_seeds),
    }


# ── API-format helpers ────────────────────────────────────────────────────────


def _is_api_ref(value: Any) -> bool:
    """Return True if *value* is a ComfyUI API node reference ``[node_id, slot]``."""
    return isinstance(value, list) and len(value) == 2


def _resolve_text_api(value: Any, workflow: dict, depth: int = 0) -> str | None:
    """Resolve a text input value in API format, following single-hop references.

    Handles both plain strings and references to primitive/text passthrough nodes
    (e.g. ``PrimitiveStringMultiline``). A node that names its text otherwise
    (``LoRACharacterPromptBuilder``) answers with its longest string, as
    :func:`_extract_text_from_node_ui` reads the same node: what it builds from
    that is not in the graph, and its own text is the prompt as far as the
    file says.

    Behind a prompt enhancer the answer is the words it rewrites, and ``None``
    where its input is put together from those and its instructions: no rule
    tells the two apart there, and instructions are not the prompt.
    """
    if depth > _MAX_FOLLOW_DEPTH:
        return None
    if isinstance(value, str):
        return value
    if _is_api_ref(value):
        ref_node = workflow.get(str(value[0]))
        if not isinstance(ref_node, dict):
            return None
        inputs = ref_node.get("inputs") or {}
        class_type = ref_node.get("class_type")
        if class_type == "PreviewAny":
            return _resolve_text_api(inputs.get("source"), workflow, depth + 1)
        if class_type in _SWITCH_CLASSES:
            return _switched_text(inputs, workflow, depth + 1)
        if class_type == "StringConcatenate":
            # What a language model adds to a text is not in the file.
            halves = [
                None
                if _is_model_text(half, workflow)
                else _resolve_text_api(half, workflow, depth + 1)
                for half in (inputs.get("string_a"), inputs.get("string_b"))
            ]
            if None in halves:
                return halves[0] if halves[1] is None else halves[1]
            delimiter = inputs.get("delimiter")
            return (delimiter if isinstance(delimiter, str) else "").join(halves)
        if class_type == "StringReplace":
            text, find, new = (
                _resolve_text_api(inputs.get(name), workflow, depth + 1)
                for name in ("string", "find", "replace")
            )
            return text if None in (text, find, new) else text.replace(find, new)
        words = _behind_enhancer(workflow, value)
        if words is not None:
            text = (workflow[words[0]].get("inputs") or {}).get(words[1])
            if _text_source(text, workflow).get("class_type") in _TEXT_BUILD_CLASSES:
                return None
            return _resolve_text_api(text, workflow, depth + 1) or None
        if class_type == "RegexExtract":
            # What it cuts out is the prompt, not the text it cuts from.
            return None
        if class_type.startswith(_HOSTED_LANGUAGE_MODELS):
            # Its prompt is the words only when the instructions are in the
            # field for them. Otherwise it can hold both.
            if any(inputs.get(name) for name in _SYSTEM_PROMPT_FIELDS):
                return _resolve_text_api(_own_prompt(inputs), workflow, depth + 1)
            return None
        for key in ("value", "text", "string"):
            v = inputs.get(key)
            if v is not None:
                return _resolve_text_api(v, workflow, depth + 1)
        # Only a string with a space in it that does not end as a model or a
        # picture file does: a file name, a path or a choice (``Random``) is
        # one word or carries its extension, and this answer is stored as the
        # picture's prompt.
        # ponytail: a one-word prompt on such a node reads as no prompt, and a
        # spaced path to any other kind of file as one; type the output from
        # object_info if either turns up.
        candidates = [
            v.strip()
            for v in inputs.values()
            if isinstance(v, str)
            and len(v.split()) > 1
            and v.strip().lower() not in _TEXT_CONTROL_VALUES
            and not v.strip().lower().endswith(MODEL_EXTENSIONS + IMAGE_EXTENSIONS)
        ]
        if candidates:
            return max(candidates, key=len)
    return None


def _readers(workflow: dict) -> dict[str, list[str]]:
    """By node id, the nodes of an API-format graph that read its output."""
    readers: dict[str, list[str]] = {}
    for node_id, node in workflow.items():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        for value in inputs.values() if isinstance(inputs, dict) else ():
            if _is_api_ref(value):
                readers.setdefault(str(value[0]), []).append(str(node_id))
    return readers


def _second_pass_ids(workflow: dict) -> set[str]:
    """The nodes that only run on what a sampler made, and the noise for those.

    The second half of a model in two (Wan 2.2), an upscale pass (LTX-2) and a
    decoder that samples hold a seed the picture was not made with, and stand
    anywhere in the graph.
    """
    readers = _readers(workflow)
    samplers = {
        str(node_id)
        for node_id, node in workflow.items()
        if isinstance(node, dict) and node.get("class_type") in _SAMPLING_CLASSES
    }
    behind: set[str] = set()
    waiting = [reader for node_id in samplers for reader in readers.get(node_id, [])]
    while waiting:
        node_id = waiting.pop()
        if node_id not in behind:
            behind.add(node_id)
            waiting.extend(readers.get(node_id, []))
    return behind | {
        source
        for source, used_by in readers.items()
        if behind.issuperset(used_by) and source not in samplers
    }


def _seed_api(inputs: dict, workflow: dict) -> int | None:
    """The seed of an API-format sampler: its own, or what a seed node hands it."""
    for field in _SEED_FIELDS:
        seed = inputs.get(field)
        if _is_api_ref(seed):
            node = workflow.get(str(seed[0]))
            if not isinstance(node, dict):
                continue
            if node.get("class_type") not in _SEED_NODE_CLASSES:
                continue
            held = node.get("inputs") or {}
            seed = held.get("seed", held.get("value"))
        if isinstance(seed, int) and not isinstance(seed, bool):
            return seed
    return None


def _text_source_id(value: Any, workflow: dict) -> str | None:
    """The node a text comes from, before any that hand it on."""
    for _ in range(_MAX_FOLLOW_DEPTH):
        node = workflow.get(str(value[0])) if _is_api_ref(value) else None
        if not isinstance(node, dict):
            break
        if node.get("class_type") not in _TEXT_HANDED_ON:
            return str(value[0])
        value = (node.get("inputs") or {}).get(_TEXT_HANDED_ON[node["class_type"]])
    return None


def _text_source(value: Any, workflow: dict) -> dict:
    """The node :func:`_text_source_id` names. ``{}`` if none."""
    return workflow.get(_text_source_id(value, workflow)) or {}


def _is_model_text(value: Any, workflow: dict, depth: int = 0) -> bool:
    """Whether a language model writes the text *value*, whatever a switch picks."""
    node = _text_source(value, workflow)
    if node.get("class_type") in _SWITCH_CLASSES and depth < _MAX_FOLLOW_DEPTH:
        inputs = node.get("inputs") or {}
        return all(
            _is_model_text(inputs.get(side), workflow, depth + 1)
            for side in ("on_true", "on_false")
        )
    return _is_language_model(node)


def _switch_is_on(inputs: dict, workflow: dict) -> bool | None:
    """A switch's own boolean or the one wired in; ``None`` if not in the graph."""
    switch = inputs.get("switch")
    if _is_api_ref(switch):
        node = workflow.get(str(switch[0]))
        if isinstance(node, dict) and node.get("class_type") == "PrimitiveBoolean":
            switch = (node.get("inputs") or {}).get("value")
    return switch if isinstance(switch, bool) else None


def _switched_text(inputs: dict, workflow: dict, depth: int) -> str | None:
    """The text a switch with *inputs* hands on.

    ComfyUI's templates switch a prompt enhancer on with one: the one side is
    the owner's words, the other what a language model makes of them. The words
    are the prompt on both sides, as :func:`rewritten_prompt_input` has it, so
    a picked side that is made from the other side's text answers with that
    text. A side that only puts texts together is read as it is, with what it
    adds or replaces. A switch whose boolean is not in the graph answers where
    both sides agree.
    """

    def side(on: bool) -> str | None:
        picked, other = inputs.get("on_true"), inputs.get("on_false")
        if not on:
            picked, other = other, picked
        joined = _SWITCH_CLASSES | _TEXT_BUILD_CLASSES
        source = _text_source(picked, workflow)
        if source and source.get("class_type") not in joined:
            words = _resolve_text_api(other, workflow, depth)
            if words and _is_made_from(words, picked, workflow):
                return words
        return _resolve_text_api(picked, workflow, depth)

    switch = _switch_is_on(inputs, workflow)
    if switch is not None:
        return side(switch)
    text = side(True)
    return text if text == side(False) else None


def upstream_nodes(value: Any, workflow: dict) -> set[str]:
    """The ids of every node behind the link *value*, its own included."""
    waiting, seen = [value], set()
    while waiting:
        value = waiting.pop()
        if not _is_api_ref(value) or str(value[0]) in seen:
            continue
        node = workflow.get(str(value[0]))
        if not isinstance(node, dict):
            continue
        seen.add(str(value[0]))
        waiting.extend((node.get("inputs") or {}).values())
    return seen


def _is_made_from(text: str, value: list, workflow: dict) -> bool:
    """Whether a node upstream of the link *value* holds *text* as its own."""
    return any(
        text in (workflow[node_id].get("inputs") or {}).values()
        for node_id in upstream_nodes(value, workflow)
    )


def rewritten_prompt_input(workflow: dict, node_id: str, field: str) -> tuple[str, str]:
    """Where the words a prompt enhancer rewrote into *node_id*'s *field* are.

    Follows the text link back through the enhancer: its JSON extraction, the
    ``TextGenerate`` call, and a ``StringReplace`` that puts the words into its
    instructions (``replace``, when ``find`` is in a literal ``string``). Those
    words are the prompt: what reaches the encoder is the model's rewrite.
    An enhancer that a switch turned on has them on the switch's other side.
    ``(node_id, field)`` itself when no enhancer is on the way.
    """
    value = ((workflow.get(str(node_id)) or {}).get("inputs") or {}).get(field)
    return (
        _behind_enhancer(workflow, value)
        or _switched_enhancer(workflow, value)
        or (str(node_id), field)
    )


def _behind_enhancer(workflow: dict, value: Any) -> tuple[str, str] | None:
    """:func:`rewritten_prompt_input` from the link *value*; ``None`` if none."""
    at, rewritten = None, False
    for _ in range(_MAX_FOLLOW_DEPTH):
        if not _is_api_ref(value):
            break
        source = workflow.get(str(value[0])) or {}
        class_type = source.get("class_type")
        inputs = source.get("inputs") or {}
        if class_type in PROMPT_REWRITE_INPUTS:
            rewritten = rewritten or class_type.startswith("TextGenerate")
            at = (str(value[0]), PROMPT_REWRITE_INPUTS[class_type])
        elif (
            class_type == "StringReplace"
            and rewritten
            and isinstance(inputs.get("string"), str)
            and isinstance(inputs.get("find"), str)
            and inputs["find"]
            and inputs["find"] in inputs["string"]
        ):
            at = (str(value[0]), "replace")
        else:
            break
        value = inputs.get(at[1])
    return at if rewritten else None


def _switched_enhancer(workflow: dict, value: Any) -> tuple[str, str] | None:
    """The input of a switch with the words that its picked side rewrites.

    Both sides start at the same node: the one hands the owner's words on, the
    other rewrites them. Which node does the rewriting does not matter. A side
    that only puts texts together is not one (:func:`_switched_text`), and
    ``None`` is also the answer when the switch's boolean is not in the graph.
    """
    switch_id = _text_source_id(value, workflow)
    switch = workflow.get(switch_id) or {}
    inputs = switch.get("inputs") or {}
    on = _switch_is_on(inputs, workflow)
    if switch.get("class_type") not in _SWITCH_CLASSES or on is None:
        return None
    picked, other = ("on_true", "on_false") if on else ("on_false", "on_true")
    rewriter = _text_source_id(inputs.get(picked), workflow)
    words = _text_source_id(inputs.get(other), workflow)
    if (
        rewriter in (None, words)
        or workflow[rewriter].get("class_type") in _SWITCH_CLASSES | _TEXT_BUILD_CLASSES
        or words not in upstream_nodes(inputs[picked], workflow)
    ):
        return None
    return switch_id, other


def _is_picture_input(name: Any) -> bool:
    """An image or video input by name."""
    return _is_image_input(name) or str(name).split(".")[0] in ("video", "frames")


def _is_image_input(name: Any) -> bool:
    """An image input by name: ``image``, ``image_1``, ``images.image_1``."""
    return str(name).split(".")[0].split("_")[0] in ("image", "images")


def blank_picture_inputs(workflow: dict) -> list[tuple[str, str]]:
    """The inputs a blank picture feeds, as ``(node_id, input)``.

    A blank picture is an ``EmptyImage`` whose every reader takes it on an
    image input of a conditioning encoder: a node with a ``clip`` and no
    conditioning input of its own, the one :func:`_follow_prompt_api` reads as
    making the conditioning itself (MiniMax H3 Image's ``images.image_1``). An
    ``EmptyImage`` that feeds anything else, such as a VAE encode, is content
    and is not one. Empty when the graph has none.
    """
    readers: dict[str, list[tuple[str, str]]] = {}
    for node_id, node in workflow.items():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        for name, value in (inputs or {}).items():
            if _is_api_ref(value):
                readers.setdefault(str(value[0]), []).append((str(node_id), name))
    found: list[tuple[str, str]] = []
    for empty_id, node in workflow.items():
        if not isinstance(node, dict) or node.get("class_type") != "EmptyImage":
            continue
        links = readers.get(str(empty_id), [])
        if links and all(
            _is_image_input(name) and _is_encoder_inputs(workflow.get(reader))
            for reader, name in links
        ):
            found.extend(links)
    return found


# A speed LoRA's switch names speed in its title or its LoRA's file: ComfyUI's
# templates have "Enable Lightning LoRA", "Enable 4steps LoRA", "Turbo LoRA",
# "Enable Distill LoRA?" and "Enable lightx2v lora".
# Bounded by letters, not by \b: LoRA files join words with "_", a word
# character, and "distillation" is no distil LoRA.
_SPEED_LORA_RE = re.compile(
    r"(?<![a-z])(?:lightning|lightx2v|turbo|distill?)(?![a-z])|\d\s*-?\s*steps?(?![a-z])",
    re.I,
)


def lightning_switches(workflow: dict) -> list[str]:
    """The ``PrimitiveBoolean`` nodes that switch a speed LoRA in, by node id.

    One feeds the ``switch`` of a ``ComfySwitchNode`` whose ``on_true`` is a
    LoRA loader (the model with the LoRA, its other side the model without),
    and its title or that LoRA's file names speed (:data:`_SPEED_LORA_RE`).
    Its other switches, such as the steps, read the same boolean. Empty when
    the graph has none.
    """
    found: list[str] = []
    for node in workflow.values():
        if not isinstance(node, dict) or node.get("class_type") != "ComfySwitchNode":
            continue
        inputs = node.get("inputs") or {}
        switch, on_true = inputs.get("switch"), inputs.get("on_true")
        if not (_is_api_ref(switch) and _is_api_ref(on_true)):
            continue
        boolean = workflow.get(str(switch[0]))
        lora = workflow.get(str(on_true[0]))
        if not (
            isinstance(boolean, dict)
            and boolean.get("class_type") == "PrimitiveBoolean"
            and isinstance(lora, dict)
            and "lora" in str(lora.get("class_type", "")).lower()
        ):
            continue
        title = str((boolean.get("_meta") or {}).get("title") or "")
        files = [v for v in (lora.get("inputs") or {}).values() if isinstance(v, str)]
        if _SPEED_LORA_RE.search(" ".join([title, *files])):
            if str(switch[0]) not in found:
                found.append(str(switch[0]))
    return found


def _is_encoder_inputs(node: Any) -> bool:
    """Whether *node* makes conditioning from a ``clip``, as the walk reads it."""
    inputs = (node or {}).get("inputs") or {}
    return "clip" in inputs and not any(map(_is_conditioning_input, inputs))


def lcm_sampler_nodes(workflow: dict) -> list[str]:
    """The nodes that sample with LCM, as node ids.

    A ``SamplerLCM``, and a ``KSampler`` or ``KSamplerAdvanced`` whose
    ``sampler_name`` is ``lcm``. ``SamplerLCMUpscale`` is not one: it upscales
    between steps, which a sampler select would not do.
    """
    found: list[str] = []
    for node_id, node in workflow.items():
        if not isinstance(node, dict):
            continue
        class_type = node.get("class_type")
        inputs = node.get("inputs") or {}
        if class_type == "SamplerLCM" or (
            class_type in ("KSampler", "KSamplerAdvanced")
            and inputs.get("sampler_name") == "lcm"
        ):
            found.append(str(node_id))
    return found


def _follow_prompt_api(
    node_id: str,
    workflow: dict,
    depth: int = 0,
    side: str = "positive",
) -> str | None:
    """Walk upstream conditioning links in API format to find prompt text.

    ``side`` names the conditioning input a passthrough node is followed
    through, so the same walk reaches the negative encoder: a node that takes
    both (a ControlNet applier, a conditioning combine) has to be followed on
    the side the caller started on, or the negative chain arrives at the
    positive prompt.
    """
    if depth > _MAX_FOLLOW_DEPTH:
        return None
    node = workflow.get(str(node_id))
    if not isinstance(node, dict):
        return None
    class_type = node.get("class_type", "")
    inputs = node.get("inputs") or {}

    # A zeroed negative has no prompt, however the zeroing node is wired to the
    # positive one. Only the negative side stops here: a walk up the positive
    # side is read as it always was.
    if side == "negative" and class_type in ZEROED_CONDITIONING_CLASSES:
        return None

    # A combine carries the prompt only where both branches carry the same one.
    if class_type in CONDITIONING_COMBINE_CLASSES:
        return _agreed_prompt(
            [
                _follow_prompt_api(str(inputs[name][0]), workflow, depth + 1, side)
                if _is_api_ref(inputs.get(name))
                else None
                for name in ("conditioning_1", "conditioning_2")
            ]
        )

    # An encoder, by the rule `workflow_io` detects a run's prompt nodes by: a
    # `TextEncode` class, or a node that takes `clip` and no conditioning, so
    # makes the conditioning itself (`MiniMaxH3ImageToVideo`).
    if "TextEncode" in class_type or (
        "clip" in inputs and not any(map(_is_conditioning_input, inputs))
    ):
        # One that makes both sides keeps its negative in a field of its own.
        fields = PROMPT_FIELDS
        if side == "negative" and any(name in inputs for name in NEGATIVE_FIELDS):
            fields = NEGATIVE_FIELDS
        name = next((name for name in fields if name in inputs), None)
        if name is None:
            return None
        return _resolve_text_api(inputs.get(name), workflow, depth + 1)

    # Follow conditioning passthrough nodes upstream, **the caller's side
    # first**: a node carrying both a generic `conditioning` and a named
    # `positive`/`negative` is followed on the side this walk started on, or
    # the negative chain arrives at the positive prompt - the exact failure
    # `side` exists to prevent, which trying the generic key first reinstated.
    for key in (side, "conditioning"):
        ref = inputs.get(key)
        if _is_api_ref(ref):
            result = _follow_prompt_api(str(ref[0]), workflow, depth + 1, side)
            if result is not None:
                return result
    return None


def _own_prompt(inputs: dict) -> Any:
    """What a node holds as its own prompt: a text, a link, or ``None``."""
    return next(
        (inputs[name] for name in _OWN_PROMPT_FIELDS if inputs.get(name) is not None),
        None,
    )


def _is_language_model(node: dict) -> bool:
    """Whether *node* answers a prompt with a text, on this machine or hosted."""
    return str(node.get("class_type")).startswith(
        ("TextGenerate", *_HOSTED_LANGUAGE_MODELS)
    )


def _gives_no_picture(node: dict) -> bool:
    """Whether *node* reads a picture and answers only with a text or a size."""
    return node.get("class_type") == "GetImageSize" or _is_language_model(node)


def _picture_makers(workflow: dict) -> list[dict]:
    """The inputs of the nodes that made the saved picture from their own prompt.

    A paid node needs no encoder and no sampler: words go in and a picture
    comes out. The walk goes back from the nodes that save a picture and stops
    at the first such node on each way, because what lies behind it only made
    its reference pictures. It follows no link that carries conditioning, and
    it passes by a node that answers with a text or a size.
    """
    readers = _readers(workflow)
    pictures = {
        str(node_id): str(node.get("class_type"))
        for node_id, node in workflow.items()
        if isinstance(node, dict)
        and not _gives_no_picture(node)
        and any(
            _is_picture_input(name) and _is_api_ref(value)
            for name, value in (node.get("inputs") or {}).items()
        )
    }
    shown = {
        node_id
        for node_id, class_type in pictures.items()
        if class_type.startswith(("Preview", "ImageCompare"))
    }
    # A save node may hand its picture on. Any other node that does so saves
    # nothing, also when a preview is all that reads it.
    saved = [
        node_id
        for node_id, class_type in pictures.items()
        if "Save" in class_type or not (node_id in shown or readers.get(node_id))
    ]
    # What is only looked at counts when the graph saves nothing.
    waiting = saved or list(shown)
    found, seen = [], set()
    while waiting:
        node_id = str(waiting.pop())
        node = workflow.get(node_id)
        if node_id in seen or not isinstance(node, dict) or _gives_no_picture(node):
            continue
        seen.add(node_id)
        inputs = node.get("inputs") or {}
        if _own_prompt(inputs) is not None:
            found.append(inputs)
            continue
        waiting.extend(
            value[0]
            for name, value in inputs.items()
            if _is_api_ref(value) and not _is_conditioning_input(name)
        )
    return found


def _dead_loader_ids(workflow: dict) -> set[str]:
    """The model and LoRA loaders of an API graph that feed nothing.

    A loader only other such loaders read, transitively: a left-over UNET and
    the LoRA on it, wired into nothing. ComfyUI runs backwards from its outputs,
    so those never ran, and crediting them shows a LoRA the picture never
    loaded. Any other node nothing reads is taken for an output: plenty of
    savers (a sampler that saves its own picture, a pack's previewer) carry no
    name that says so, and dropping a LoRA that did run is the worse mistake.
    A graph with no such node (loaders alone) says nothing about what ran, so
    nothing in it is dead.
    """
    nodes = {
        str(node_id): node
        for node_id, node in workflow.items()
        if isinstance(node, dict)
    }
    loaders = {
        node_id
        for node_id, node in nodes.items()
        if node.get("class_type") in _CHECKPOINT_CLASSES | _UNET_CLASSES | _LORA_CLASSES
    }
    if not nodes.keys() - loaders:
        return set()
    dead: set[str] = set()
    while True:
        read = {
            str(value[0])
            for node_id, node in nodes.items()
            if node_id not in dead
            for value in (node.get("inputs") or {}).values()
            if is_link(value)
        }
        newly_dead = loaders - dead - read
        if not newly_dead:
            return dead
        dead |= newly_dead


def _extract_generation_info_api(workflow: dict) -> dict:
    """Extract models, LoRAs, and positive prompt from an API-format workflow.

    API format stores each node as a top-level dict keyed by node id, with
    named ``inputs`` dicts rather than positional widget arrays.
    """
    models: list[str] = []
    loras: list[str] = []
    positive_prompt: str | None = None
    seeds: list[int] = []
    second_pass_seeds: list[int] = []
    second_pass = _second_pass_ids(workflow)
    dead = _dead_loader_ids(workflow)
    guided = False

    for node_id, node in workflow.items():
        if not isinstance(node, dict):
            continue
        class_type = node.get("class_type", "")
        inputs = node.get("inputs") or {}
        if str(node_id) in dead:
            continue

        if class_type in _CHECKPOINT_CLASSES:
            name = inputs.get("ckpt_name")
            if isinstance(name, str) and name:
                models.append(name)

        elif class_type in _UNET_CLASSES:
            name = inputs.get("unet_name")
            if isinstance(name, str) and name:
                models.append(name)

        elif class_type in _LORA_CLASSES:
            name = inputs.get("lora_name")
            if isinstance(name, str) and name:
                loras.append(name)

        elif _guider_prompt_inputs(class_type):
            guided = True
            if positive_prompt is None:
                ref = next(
                    (
                        inputs[name]
                        for name in _guider_prompt_inputs(class_type)
                        if name in inputs
                    ),
                    None,
                )
                if _is_api_ref(ref):
                    positive_prompt = _follow_prompt_api(str(ref[0]), workflow)

        if class_type in _SEED_CLASSES:
            seed = _seed_api(inputs, workflow)
            if seed is not None:
                late = str(node_id) in second_pass
                (second_pass_seeds if late else seeds).append(seed)

    if not guided:
        made_by = _picture_makers(workflow)
        positive_prompt = _agreed_prompt(
            [_resolve_text_api(_own_prompt(inputs), workflow) for inputs in made_by]
        )
        made_with = {_seed_api(inputs, workflow) for inputs in made_by}
        if len(made_with) == 1:
            seeds.extend(made_with - {None})

    positive_prompt, prompt_assist = split_prompt_assist(positive_prompt, workflow)
    return {
        "models": models,
        "loras": loras,
        "positive_prompt": positive_prompt,
        "seed": next(iter(seeds + second_pass_seeds), None),
        "prompt_assist": prompt_assist,
    }


# ── prompt assist stamp ───────────────────────────────────────────────────────

#: The ``_meta`` key a run's prompt assist (backend §25) records what it added
#: under, on the node holding the prompt literal. ``_meta`` is volatile to
#: every workflow hash, so the stamp never changes a picture's workflow.
PROMPT_ASSIST_META = "pixlstash_prompt_assist"


def prompt_assist_tail(stamp: Any) -> str | None:
    """What a ``v: 1`` stamp says was added after the owner's words.

    ``joiner`` and then the parts' texts joined by single spaces. ``None`` for
    a stamp this build cannot read, or one that added nothing.
    """
    try:
        texts = [part["text"] for part in stamp["parts"]]
        if stamp["v"] != 1 or not isinstance(stamp["joiner"], str) or not texts:
            return None
        if not all(isinstance(text, str) and text for text in texts):
            return None
        return stamp["joiner"] + " ".join(texts)
    except (KeyError, TypeError):
        return None


def split_prompt_assist(
    text: Any, workflow: dict, node_id: Any = None
) -> tuple[Any, dict | None]:
    """The owner's words in a prompt literal, and the stamp of what a run added.

    The one reader of :data:`PROMPT_ASSIST_META`. A stamp is trusted only
    where *text* ends with exactly what it says was added, after some words
    of the owner's; otherwise the whole literal is the owner's prompt (a file
    edited elsewhere) and the mismatch is logged. With *node_id*, the node
    holding the literal, only that node's stamp is read: the run writes the
    stamp there. Without it (a recipe read, whose text may come through a
    primitive), any stamp whose lines end the text is the one.
    """
    if not isinstance(text, str):
        return text, None
    stamps = [
        node["_meta"][PROMPT_ASSIST_META]
        for nid, node in workflow.items()
        if (node_id is None or str(nid) == str(node_id))
        and isinstance(node, dict)
        and isinstance(node.get("_meta"), dict)
        and PROMPT_ASSIST_META in node["_meta"]
    ]
    for stamp in stamps:
        tail = prompt_assist_tail(stamp)
        if tail and len(text) > len(tail) and text.endswith(tail):
            return text[: -len(tail)], stamp
    if stamps:
        logger.info(
            "A prompt assist stamp does not match the end of the prompt, so the "
            "whole prompt is read as the owner's words (%d stamps, %d characters).",
            len(stamps),
            len(text),
        )
    return text, None


# ── public extraction API ─────────────────────────────────────────────────────


def extract_generation_info(workflow: dict) -> dict:
    """Extract model names, LoRA names, and positive prompt from a workflow.

    Works with both serialisations, and which one this is is
    :func:`is_api_format`'s answer rather than a second opinion taken here
    (#1482): a document carrying the ``last_node_id`` / ``last_link_id`` hints
    is the editor graph even where its body would read as a flat node map, and
    is read as one rather than walked as both.

    Args:
        workflow: A parsed ComfyUI workflow dict as returned by
            ``find_comfy_workflow``.

    Returns:
        A dict with keys:

        - ``models`` (list[str]): checkpoint / UNET file names found in
          loader nodes.
        - ``loras`` (list[str]): LoRA file names found in LoRA loader nodes.
        - ``positive_prompt`` (str | None): text from the CLIPTextEncode node
          connected to the sampler's ``positive`` input, or ``None`` if the
          chain could not be resolved. The owner's words only: what a
          run's prompt assist added is cut off (:func:`split_prompt_assist`).
        - ``seed`` (int | None): the seed value used for sampling, taken from
          the ``seed`` widget of ``KSampler``/``KSamplerAdvanced`` or the
          ``noise_seed`` input of ``RandomNoise``.
        - ``prompt_assist`` (dict | None, API format only): the stamp of
          what was cut off, ``None`` where nothing was.
    """
    # The format check used to sit outside this `try`, so a non-dict raised
    # `AttributeError` at the caller. `is_api_format` answers for one instead
    # ("not the API format"), the UI reader then raises inside the `try`, and
    # such a caller now gets the empty result and a logged traceback. No
    # caller passes one; the widened `except` is the cost of the single sniff.
    try:
        if not is_api_format(workflow):
            return _extract_generation_info_ui(workflow)
        return _extract_generation_info_api(workflow)
    except Exception:
        logger.warning("Failed to extract generation info from workflow", exc_info=True)
        return {"models": [], "loras": [], "positive_prompt": None, "seed": None}


# The loaders whose model name is the FIRST widget value, for the UI-format
# node that declares no inputs at all and is therefore a bare positional array.
# The three families, and the loaders whose model name is their ONLY widget
# (ComfyUI's `/object_info`; DiffControlNetLoader's other input is a MODEL
# link). Every other loader in the map below either interleaves its widgets or
# carries several, and a positional guess there would name the wrong file
# rather than none.
_ONE_WIDGET_LOADERS = frozenset(
    {
        "ControlNetLoader",
        "DiffControlNetLoader",
        "UpscaleModelLoader",
        "StyleModelLoader",
    }
)
_NAME_FIRST_CLASSES = (
    _CHECKPOINT_CLASSES | _UNET_CLASSES | _LORA_CLASSES | _ONE_WIDGET_LOADERS
)

# `config_name` is a YAML beside the checkpoint, not a model: it reaches no
# shelf row and would draw a mark for a file nobody loads.
_NOT_A_MODEL_WIDGET = frozenset({"config_name"})

# The ComfyUI-PixlStash loaders that name a ControlNet or an upscale model by
# digest. Read for a card only, never through `MODEL_FILENAME_FIELDS`: the
# pre-flight would then check a digest against ComfyUI's filename combo. The
# card's shelf lookup resolves a digest as it resolves a filename (#1939).
_PACK_DIGEST_WIDGETS = {
    PIXLSTASH_CONTROLNET_LOADER: CONTROLNET_LOADER_DIGEST,
    PIXLSTASH_UPSCALE_MODEL_LOADER: UPSCALE_MODEL_LOADER_DIGEST,
}


@lru_cache(maxsize=1)
def _base_model_widgets() -> tuple[str, ...]:
    """Every widget that names a BASE MODEL, in a fixed order.

    Read in addition to the loader's own widgets because
    ``CHECKPOINT_WIDGETS`` - not a list of loader classes - is where "what
    counts as a base model" is decided. A class list cannot answer for a node
    it has never heard of, and two of these widgets reach a card through
    PixlStash's own ComfyUI node (``checkpoint_id``) and through Diffusers,
    neither of which the pre-flight map names.

    **Derived, never copied**, for the reason ``BASE_MODEL_KINDS`` is derived:
    a sixth widget added to that set has to reach this the same day. The
    import is local only because ``workflow_identity`` reaches back into this
    module through ``workflow_io`` -> ``comfyui_service``, so a top-level one
    is a cycle - the single case CLAUDE.md sanctions a local import for.
    """
    from pixlstash.services.workflow_identity import CHECKPOINT_WIDGETS

    return tuple(sorted(CHECKPOINT_WIDGETS))


def _model_widgets_of(class_type: str) -> tuple[str, ...]:
    """Every widget of this loader that holds a model file name."""
    return tuple(
        field
        for field in model_filename_fields(class_type)
        if field not in _NOT_A_MODEL_WIDGET
    )


def loaded_model_widgets(workflow: dict) -> list[tuple[str, str]]:
    """``[(widget name, filename)]`` for every model loader in *workflow*.

    Both serialisations, like :func:`extract_generation_info`, and the same
    best effort: a **UI-format** file names its widget values by position, so a
    name is read off ``widgets_values`` through the node's declared inputs, and
    falls back to slot 0 only for the loaders whose model name is the first
    widget (:data:`_NAME_FIRST_CLASSES`).

    **Which widget each loader reads is ``MODEL_FILENAME_FIELDS``'** (through
    ``model_filename_fields``, so a ComfyUI-MultiGPU wrapper reads as the
    loader it wraps), the map
    the pre-flight check already uses, rather than a list of its own: a card
    built from these is read beside one built from a stored slot list, and two
    answers to "which widget names a model" is how the two drift. That map
    carries the VAE, CLIP, ControlNet, upscale and Diffusers loaders as well as
    the three that name a base model, so each recovered slot arrives under a
    widget ``workflow_card_service.slot_kind`` turns into its real kind, or a
    LoRA widget (``is_lora_widget``), which the card files as a LoRA.

    It is still a list of classes, and no list of classes is every loader there
    is: a graph loading through a custom node recovers nothing for it. That is
    why an empty answer means "this document did not say" and never "this
    workflow loads no models" -- and why a card drawn from this must not turn
    a missing slot into a claim (``utils/workflowCard.checkpointUnread``).

    The pack's ControlNet and upscale loaders name their file by digest and
    are read as well (:data:`_PACK_DIGEST_WIDGETS`), under their digest widget.

    Muted and bypassed nodes are skipped, because they do not load anything
    when the workflow runs, and so is a loader no node reads beside one that
    is read: a leftover second checkpoint loader wired into nothing never
    runs either, and a card naming it names a model the workflow does not
    use. A graph that wires none of its loaders says nothing about which are
    used, and every one is read.

    Order is document order, which is the order a reader sees the loaders in.
    Duplicates are kept: two LoRA loaders holding one file is two slots.
    """
    if not isinstance(workflow, dict):
        return []
    if is_api_format(workflow):
        read = {
            str(value[0])
            for node in workflow.values()
            if isinstance(node, dict) and isinstance(node.get("inputs"), dict)
            for value in node["inputs"].values()
            if is_link(value)
        }
        by_node = []
        for node_id, node in workflow.items():
            if not isinstance(node, dict):
                continue
            named = [
                (widget, value)
                for _id, _cls, widget, value in iter_model_fields_api(
                    {node_id: node}, shelf_ids_as_text=True
                )
            ]
            digest = _PACK_DIGEST_WIDGETS.get(node.get("class_type"))
            inputs = node.get("inputs")
            value = inputs.get(digest) if digest and isinstance(inputs, dict) else None
            value = _pack_digest(value)
            if value:
                named.append((digest, value))
            if named:
                by_node.append((str(node_id) in read, named))
        return _wired_loaders(by_node)
    return _loaded_model_widgets_ui(workflow)


def _wired_loaders(by_node: list[tuple[bool, list]]) -> list[tuple[str, str]]:
    """The models of each ``(read, models)`` loader, less the unread ones.

    Only when some loader is read: see :func:`loaded_model_widgets`.
    """
    wired = any(read for read, _named in by_node)
    return [pair for read, named in by_node if read or not wired for pair in named]


def _loaded_model_widgets_ui(workflow: dict) -> list[tuple[str, str]]:
    by_node = []
    for graph in _iter_ui_graphs(workflow):
        for node in graph.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            # mode 2 = muted/never, mode 4 = bypassed - skip both.
            if node.get("mode", 0) not in (0, None):
                continue
            class_type = node.get("type", "")
            widgets = _model_widgets_of(class_type)
            named = [(widget, _get_widget_value_ui(node, widget)) for widget in widgets]
            if (
                widgets
                and all(value is None for _, value in named)
                and class_type in _NAME_FIRST_CLASSES
            ):
                # No input declared the widget, so the array is bare and the
                # model name is slot 0 - true of these loaders only.
                values = node.get("widgets_values") or []
                named = [(widgets[0], values[0] if values else None)]
            named.extend(
                (widget, _get_widget_value_ui(node, widget))
                for widget in _base_model_widgets()
                if widget not in widgets
            )
            digest = _PACK_DIGEST_WIDGETS.get(class_type)
            if digest:
                # The digest is the pack loader's only widget, so a bare
                # array holds it at slot 0.
                value = _get_widget_value_ui(node, digest)
                if value is None:
                    value = (node.get("widgets_values") or [None])[0]
                named.append((digest, _pack_digest(value)))
            named = [(widget, _shelf_id_text(widget, value)) for widget, value in named]
            named = [(w, v) for w, v in named if isinstance(v, str) and v]
            if named:
                # A node declaring no outputs says nothing, and is read.
                outputs = node.get("outputs")
                read = (
                    not isinstance(outputs, list)
                    or not outputs
                    or any(
                        isinstance(out, dict) and out.get("links") for out in outputs
                    )
                )
                by_node.append((read, named))
    return _wired_loaders(by_node)


def _pack_digest(value):
    """*value* lowercased when it is a digest, else ``None``.

    The structural hash's rule for a digest widget
    (``workflow_hash.structural_widget_value``): anything else in one names
    nothing, so prose typed there never becomes a ControlNet on a card.
    """
    if not isinstance(value, str):
        return None
    lowered = value.lower()
    # `fullmatch`: the pattern's `$` also matches before a trailing newline.
    return lowered if DIGEST_PREFIX_RE.fullmatch(lowered) else None


def _shelf_id_text(widget: str, value):
    """A shelf loader's id as text: a JSON number is an id the node runs.

    The node does ``str(checkpoint_id)``, so ``77`` and ``"77"`` load the same
    row (``workflow_hash.structural_widget_value`` reads it the same way).
    """
    if (
        widget == SHELF_ID_FIELD
        and isinstance(value, int)
        and not isinstance(value, bool)
    ):
        return str(value)
    return value


def iter_model_fields_api(workflow: dict, *, shelf_ids_as_text: bool = False):
    """Yield ``(node_id, class_type, widget, filename)`` for an API graph.

    The one walk over "which widget of which loader names a model file" in an
    API-format graph: :func:`loaded_model_widgets` reads through it, and so do
    the clone dialog's slot list and ``apply_filename_swap``'s rewrite, which
    must agree with it about which fields a swap reaches.

    *shelf_ids_as_text* also yields a numeric ``checkpoint_id`` as text, for a
    reader that names models; a rewrite keeps seeing only what it can rewrite.
    """
    for node_id, node in (workflow or {}).items():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        class_type = node.get("class_type", "")
        widgets = _model_widgets_of(class_type)
        for widget in (
            *widgets,
            *(w for w in _base_model_widgets() if w not in widgets),
        ):
            value = inputs.get(widget)
            if shelf_ids_as_text:
                value = _shelf_id_text(widget, value)
            if isinstance(value, str) and value:
                yield node_id, class_type, widget, value


def extract_recipe_extras(workflow: dict) -> dict:
    """The negative prompt and the sampler settings of an **API-format** graph.

    Split from :func:`extract_generation_info` rather than folded into it
    because only the API format is read here: the recipe endpoint works on the
    embedded ``prompt`` chunk, and a UI graph reaching this would quietly
    report no settings at all. A caller holding a UI graph gets the same empty
    answer as one holding a graph with no sampler, which is honest for both.

    Args:
        workflow: The API-format graph.

    Returns:
        ``{"negative_prompt": str | None, "settings": {field: value}}``. The
        first node that names a field wins, and that is **iteration order, not
        execution order**: a graph that samples twice (a hires-fix pass) can
        report the second pass's step count beside the first's CFG. Reading it
        as "the settings of the pass that made the picture" is therefore wrong;
        it is "what this graph says", which is what a recipe read can honestly
        offer without walking the execution graph. The size is the exception:
        an empty latent's, worked out from a Resolution Selector when wired,
        wins over another node's ``width`` (an SDXL text encoder's 4096),
        because a run writes it back onto that latent. A graph with no empty
        latent (image-to-video) reads it off the node that hands out the
        latent, and failing that off the first node naming a ``width``
        (``workflow_parameters.size_inputs``).
    """
    # Local: workflow_parameters -> workflow_io -> this module is a cycle.
    from pixlstash.services.workflow_parameters import linked_size, size_inputs

    negative_prompt: str | None = None
    settings: dict[str, Any] = {}
    latent_size: dict[str, int] = {}
    node_named: str | None = None
    try:
        sized = size_inputs(workflow)
        for node_id, node in workflow.items():
            if not isinstance(node, dict):
                continue
            inputs = node.get("inputs") or {}
            if not isinstance(inputs, dict):
                continue
            if (
                negative_prompt is None
                and node.get("class_type", "") in _SAMPLER_CLASSES
            ):
                ref = inputs.get("negative")
                if _is_api_ref(ref):
                    negative_prompt = _follow_prompt_api(
                        str(ref[0]), workflow, side="negative"
                    )
            for field, kind in _SETTING_FIELDS.items():
                value = inputs.get(field)
                if (str(node_id), field) in sized:
                    linked = linked_size(workflow, value)
                    size = _typed_setting(value if linked is None else linked, kind)
                    if size is not None:
                        latent_size.setdefault(field, size)
                if field in settings:
                    continue
                value = _typed_setting(value, kind)
                if value is not None:
                    settings[field] = value
            # Only a fallback: a `sampler_name` some node names wins, wherever
            # it comes in the graph.
            node_named = node_named or _SAMPLER_NODE_NAMES.get(
                node.get("class_type", "")
            )
    except Exception:
        logger.warning("Failed to extract recipe extras from workflow", exc_info=True)
        return {"negative_prompt": None, "settings": {}}
    if node_named is not None:
        settings.setdefault("sampler_name", node_named)
    settings.update(latent_size)
    return {"negative_prompt": negative_prompt, "settings": settings}


def _typed_setting(value: Any, kind: type) -> Any:
    """*value* as *kind* if it is a reportable setting of that field, else ``None``.

    The field's type, not the value's kind. A graph is attacker-authorable file
    metadata, so `steps: "twenty"` and `sampler_name: 12345` both arrive as
    plausible-looking JSON and neither is a setting; a number field written as
    text is refused rather than passed on for a client to parse.

    **A non-finite float is refused, and that is not tidiness.** ``json.loads``
    accepts the ``Infinity`` and ``NaN`` literals while the response renders
    with ``allow_nan=False``, so a crafted ``prompt`` chunk would turn this
    read into a 500 for anyone holding a share token for the picture. An
    integer past the range of a float is refused on the same ground: it
    overflows the conversion rather than the renderer.

    A wired input (``[node_id, slot]``) has no value until the graph runs, and
    a bool is not a setting any of these fields declares.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    if kind is str:
        return value if isinstance(value, str) else None
    if isinstance(value, str):
        return None
    try:
        typed = kind(value)
    except (OverflowError, ValueError):
        return None
    # Only a float can be non-finite, and `math.isfinite` itself OVERFLOWS on
    # an integer too large for a float - which would have been raised out of
    # here and cost the whole settings block, not just the one field.
    if isinstance(typed, float) and not math.isfinite(typed):
        return None
    return typed


def _workflow_candidate(value: Any) -> dict | None:
    """Attempt to interpret a raw metadata value as a ComfyUI workflow dict.

    Handles string-encoded JSON and nested ``{"workflow": ...}`` wrappers.
    """
    if not value:
        return None
    if isinstance(value, str):
        trimmed = value.strip()
        if (trimmed.startswith("{") and trimmed.endswith("}")) or (
            trimmed.startswith("[") and trimmed.endswith("]")
        ):
            try:
                return json.loads(trimmed)
            except (json.JSONDecodeError, ValueError):
                return None
        return None
    if isinstance(value, dict):
        if "workflow" in value:
            inner = _workflow_candidate(value["workflow"])
            return inner if inner is not None else value
        return value
    return None


def is_comfy_workflow(value: Any) -> bool:
    """Return True if *value* looks like a ComfyUI workflow (UI or API format).

    UI format detection: contains ``nodes`` / ``links`` arrays, or
    ``last_node_id`` / ``last_link_id`` integer hints.

    API format detection: top-level values are node dicts with
    ``class_type`` + ``inputs`` keys.
    """
    if not isinstance(value, dict):
        return False
    # UI format: the same four hints, and `is_api_format` is their one reader.
    # Sound as an inversion only because a non-dict was refused two lines up -
    # `is_api_format` answers "not the API format" for one of those as well.
    if not is_api_format(value):
        return True
    # API format: most top-level entries must be node dicts
    vals = list(value.values())
    api_node_count = sum(
        1
        for v in vals
        if isinstance(v, dict)
        and isinstance(v.get("class_type"), str)
        and "inputs" in v
    )
    return api_node_count > 0 and api_node_count >= min(len(vals), 2)


class NotAWorkflowError(ValueError):
    """A document offered for import is not a ComfyUI workflow."""


def check_comfy_workflow(value: Any) -> None:
    """Refuse *value* unless it is shaped like a ComfyUI workflow file.

    Stricter than :func:`is_comfy_workflow`, which only sniffs metadata: this
    guards what gets stored, so any JSON object must not pass.

    - UI format: a non-empty ``nodes`` list whose every node has an ``id`` and
      a non-empty string ``type``, beside a ``links`` list or, where the
      schema-version-1 serialiser drops an empty ``links``, its ``state`` or
      ``last_node_id``. Those tell it from other node-graph exports (React
      Flow, n8n).
    - API format (bare, or wrapped as ``{"prompt": graph}``): at least one
      entry, and every entry other than PixlStash's own ``pixlstash_*`` keys a
      node with a non-empty string ``class_type`` and an ``inputs`` object.

    Raises:
        NotAWorkflowError: *value* is not a workflow; the message says why.
    """
    if not isinstance(value, dict):
        raise NotAWorkflowError("not a ComfyUI workflow: not a JSON object")
    if "nodes" in value:
        nodes = value["nodes"]
        if not isinstance(nodes, list) or not nodes:
            raise NotAWorkflowError("not a ComfyUI workflow: it has no nodes")
        if not (
            isinstance(value.get("links"), list)
            or (
                "links" not in value
                and (
                    isinstance(value.get("state"), dict)
                    or isinstance(value.get("last_node_id"), int)
                )
            )
        ):
            raise NotAWorkflowError("not a ComfyUI workflow: it has no links list")
        for index, node in enumerate(nodes, start=1):
            if not isinstance(node, dict) or node.get("id") is None:
                raise NotAWorkflowError(
                    f"not a ComfyUI workflow: entry {index} of its nodes has no id"
                )
            if not _is_name(node.get("type")):
                raise NotAWorkflowError(
                    f"not a ComfyUI workflow: node {_shown(node['id'])} has no type"
                )
        return
    graph = value["prompt"] if isinstance(value.get("prompt"), dict) else value
    entries = {
        key: node
        for key, node in graph.items()
        if not str(key).startswith("pixlstash_")
    }
    strays = [
        key
        for key, node in entries.items()
        if not (
            isinstance(node, dict)
            and _is_name(node.get("class_type"))
            and isinstance(node.get("inputs"), dict)
        )
    ]
    if not entries or len(strays) == len(entries):
        raise NotAWorkflowError("not a ComfyUI workflow")
    if strays:
        raise NotAWorkflowError(
            f"not a ComfyUI workflow: {_shown(strays[0])} is not a node with a "
            "class_type and inputs"
        )


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _shown(value: Any) -> str:
    """*value* quoted for a message, cut short so a huge key cannot flood it."""
    return repr(str(value)[:60])


def find_comfy_workflow(metadata: dict) -> dict | None:
    """Search well-known metadata keys for a valid ComfyUI workflow.

    Checks (in priority order):

    - ``metadata["png"]["workflow"]``
    - ``metadata["png"]["workflow_json"]``
    - ``metadata["workflow"]``
    - ``metadata["workflow_json"]``
    - ``metadata["comfyui_workflow"]``
    - ``metadata["comfyui"]["workflow"]``
    - ``metadata["comfyui"]["workflow_json"]``
    - ``metadata["png"]["prompt"]`` / ``metadata["prompt"]`` /
      ``metadata["comfyui"]["prompt"]`` (display fallback)

    The ``prompt``-chunk candidates come last so a genuine UI ``workflow``
    chunk always wins. They exist because PixlStash-generated PNGs no longer
    embed anything in the ``workflow`` chunk (issue #628); ComfyUI's own
    ``prompt`` chunk (the executed API graph) is then the only thing left to
    display. A plain-text ``prompt`` value from other tools is filtered out by
    :func:`is_comfy_workflow`.

    Returns:
        The first valid workflow dict, or ``None`` if none is found.
    """
    png = metadata.get("png") or {}
    if not isinstance(png, dict):
        png = _workflow_candidate(png) or {}

    comfyui_block = metadata.get("comfyui") or {}
    if not isinstance(comfyui_block, dict):
        comfyui_block = _workflow_candidate(comfyui_block) or {}

    candidates = [
        png.get("workflow"),
        png.get("workflow_json"),
        metadata.get("workflow"),
        metadata.get("workflow_json"),
        metadata.get("comfyui_workflow"),
        comfyui_block.get("workflow"),
        comfyui_block.get("workflow_json"),
        # Lowest priority: the API-format ``prompt`` chunk, for files with no
        # UI workflow chunk at all (e.g. PixlStash-generated PNGs, issue #628).
        png.get("prompt"),
        metadata.get("prompt"),
        comfyui_block.get("prompt"),
    ]

    for raw in candidates:
        candidate = _workflow_candidate(raw)
        if candidate and is_comfy_workflow(candidate):
            return candidate

    return None


def is_api_format(workflow: dict) -> bool:
    """Return True if *workflow* is the API/headless format, not the UI graph.

    The UI graph carries ``nodes`` / ``links`` arrays (or the ``last_node_id`` /
    ``last_link_id`` hints); the API format is a flat ``{node_id: {class_type,
    inputs}}`` dict. Only the latter is submittable to ``POST /prompt``.
    """
    if not isinstance(workflow, dict):
        return False
    return not (
        isinstance(workflow.get("nodes"), list)
        or isinstance(workflow.get("links"), list)
        or isinstance(workflow.get("last_node_id"), int)
        or isinstance(workflow.get("last_link_id"), int)
    )


def find_comfy_api_prompt(metadata: dict) -> dict | None:
    """Return the embedded ComfyUI **API-format** ``prompt`` graph, or ``None``.

    This is deliberately NOT :func:`find_comfy_workflow`. ComfyUI embeds two
    different things in a generated PNG:

    - the ``workflow`` chunk - the *UI* node graph, for reopening in the editor.
      It is **not submittable** to ``POST /prompt``.
    - the ``prompt`` chunk - the *resolved API graph the server actually
      executed*. This is the only executable one.

    Only the ``prompt`` chunk is considered here, and it must additionally pass
    :func:`is_api_format`. **This function never falls back to the UI graph**,
    and that is not the same thing as PixlStash refusing to read one: a caller
    that wants the editor chunk rebuilt into a runnable graph asks
    :func:`pixlstash.services.comfyui_ui_graph.convert_ui_graph_to_api`, which
    needs ComfyUI's ``/object_info`` to do it and refuses rather than
    approximates. Keeping the two apart is what lets a caller say which it got:
    the answer here is the graph ComfyUI actually executed, and the answer there
    is PixlStash's reading of the editor's view of it.

    Args:
        metadata: Raw embedded metadata as returned by
            ``ImageUtils.extract_embedded_metadata`` - PNG text chunks live
            under ``metadata["png"]``.

    Returns:
        The API-format graph dict, or ``None`` when the file carries no
        executable prompt (UI-graph-only, A1111, or stripped metadata).
    """
    if not metadata:
        return None

    png = metadata.get("png") or {}
    if not isinstance(png, dict):
        png = _workflow_candidate(png) or {}

    comfyui_block = metadata.get("comfyui") or {}
    if not isinstance(comfyui_block, dict):
        comfyui_block = _workflow_candidate(comfyui_block) or {}

    candidates = [
        png.get("prompt"),
        metadata.get("prompt"),
        comfyui_block.get("prompt"),
    ]

    for raw in candidates:
        candidate = _workflow_candidate(raw)
        if not candidate or not is_comfy_workflow(candidate):
            continue
        if not is_api_format(candidate):
            # A UI graph stored under the "prompt" key. Not submittable.
            logger.debug(
                "Ignoring embedded 'prompt' chunk: it holds a UI graph, not an "
                "API-format prompt."
            )
            continue
        return candidate

    return None


def collect_seed_inputs(workflow: dict) -> list[dict]:
    """List the patchable seed inputs in an API-format *workflow*.

    Used to tell the user, before they submit, whether "new seed" will actually
    change anything for this graph.

    Returns:
        A list of ``{"node_id", "class_type", "field", "value"}`` dicts, one per
        known seed input carrying a numeric value.
    """
    found: list[dict] = []
    if not isinstance(workflow, dict):
        return found
    for node_id, node in workflow.items():
        if not isinstance(node, dict):
            continue
        class_type = node.get("class_type")
        if class_type not in _SEED_CLASSES:
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for field in _SEED_FIELDS:
            value = inputs.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            found.append(
                {
                    "node_id": str(node_id),
                    "class_type": class_type,
                    "field": field,
                    "value": int(value),
                }
            )
    return found


def summarize_comfy_workflow(workflow: dict) -> dict:
    """Return basic statistics about a ComfyUI workflow.

    Returns:
        dict with keys ``node_count`` (int) and ``link_count`` (int or None).
    """
    nodes = workflow.get("nodes")
    links = workflow.get("links")

    if (
        isinstance(nodes, list)
        or (nodes and isinstance(nodes, dict))
        or isinstance(links, list)
    ):
        node_count = (
            len(nodes)
            if isinstance(nodes, list)
            else len(nodes)
            if isinstance(nodes, dict)
            else 0
        )
        link_count = (
            len(links)
            if isinstance(links, list)
            else len(links)
            if isinstance(links, dict)
            else None
        )
        return {"node_count": node_count, "link_count": link_count}

    # API format: count entries that look like nodes
    node_count = sum(
        1
        for v in workflow.values()
        if isinstance(v, dict) and isinstance(v.get("class_type"), str)
    )
    return {"node_count": node_count, "link_count": None}


def extract_comfy_workflow_info(metadata: dict) -> dict | None:
    """Extract ComfyUI workflow information from embedded image metadata.

    Args:
        metadata: The raw embedded metadata dict as returned by
            ``ImageUtils.extract_embedded_metadata``.

    Returns:
        A dict with keys:

        - ``workflow`` (dict): the parsed ComfyUI workflow object.
        - ``is_api_format`` (bool): ``True`` when the workflow is in
          API/headless format rather than the UI node-graph format.
        - ``summary`` (str): human-readable description (e.g.
          ``"Workflow · 12 nodes · 15 links"``).
        - ``models`` (list[str]): checkpoint / UNET file names.
        - ``loras`` (list[str]): LoRA file names.
        - ``positive_prompt`` (str | None): text from the CLIPTextEncode
          connected to the sampler's ``positive`` input.
        - ``seed`` (int | None): the seed value used for sampling.

        Returns ``None`` if no ComfyUI workflow is detected.
    """
    if not metadata:
        return None

    workflow = find_comfy_workflow(metadata)
    if not workflow:
        return None

    api_format = is_api_format(workflow)

    stats = summarize_comfy_workflow(workflow)
    fmt = "API Workflow" if api_format else "Workflow"
    summary_parts = [f"{fmt} · {stats['node_count']} nodes"]
    if stats["link_count"] is not None:
        summary_parts.append(f"{stats['link_count']} links")
    summary = " · ".join(summary_parts) or "Detected ComfyUI metadata"

    # **The graph shown and the graph read are two different questions.**
    # `find_comfy_workflow` prefers the UI `workflow` chunk, which is right for
    # what is displayed, copied and pasted back into ComfyUI. It is the wrong
    # source for what the picture was MADE with: the UI chunk is the editor's
    # view, read here by mapping named inputs onto positional `widgets_values`
    # and, failing that, taking the longest string in a node - so a graph whose
    # encoder is fed by a custom prompt-builder reports that node's template
    # instead of the prompt, and can miss the models and the seed entirely.
    #
    # The `prompt` chunk is the resolved graph the ComfyUI server actually
    # executed, which is why `GET /comfyui/pictures/{id}/recipe` reads only that
    # one. Facts come from it whenever the file has one; a UI-only file falls
    # back to the editor's view, which is then genuinely all there is.
    executed = find_comfy_api_prompt(metadata)
    gen_info = extract_generation_info(executed if executed is not None else workflow)

    return {
        "workflow": workflow,
        "is_api_format": api_format,
        "summary": summary,
        "models": gen_info["models"],
        "loras": gen_info["loras"],
        "positive_prompt": gen_info["positive_prompt"],
        "negative_prompt": extract_recipe_extras(executed)["negative_prompt"]
        if executed is not None
        else None,
        "seed": gen_info["seed"],
        # The seed as text as well as a number. ComfyUI draws seeds up to
        # 2**64-1 and JavaScript's Number loses precision above 2**53, so a
        # panel rendering `seed` would print the wrong digits for about half of
        # real seeds. `generation.seed` is TEXT in the vault for this reason.
        "seed_text": None if gen_info["seed"] is None else str(gen_info["seed"]),
    }


def extract_generation_columns(metadata: dict) -> dict | None:
    """The prompt, models and LoRAs a picture was made with, for its columns.

    What the import path and ``ComfyUIExtractionTask`` store in
    ``comfyui_positive_prompt``, ``comfyui_models`` and ``comfyui_loras``, which
    the Info panel, the model and LoRA filters and the text embedding read. A
    ComfyUI graph answers first (:func:`extract_comfy_workflow_info`). A file
    with none answers from its A1111 or Forge generation text, through the same
    reduction the hub files it with, so the checkpoint and LoRA names here are
    the ones its recipe lists. Its prompt is stored without the commas a removed
    LoRA tag leaves (:func:`readable_prompt`).

    Args:
        metadata: The embedded metadata dict from
            ``ImageUtils.extract_embedded_metadata``.

    Returns:
        A dict with ``positive_prompt`` (str or None), ``models`` and ``loras``
        (lists of file names), or ``None`` when the file has neither kind of
        generation data.
    """
    info = extract_comfy_workflow_info(metadata)
    if info is not None:
        return {
            "positive_prompt": info.get("positive_prompt") or None,
            "models": info.get("models") or [],
            "loras": info.get("loras") or [],
        }
    recipe = reduce_a1111(metadata)
    if recipe is None:
        return None
    widgets = {
        node_id: dict(node.instance_widgets) for node_id, node in recipe.nodes.items()
    }
    # Every checkpoint the run loaded, as a ComfyUI graph lists each loader's.
    models: list[str] = []
    for node_id in ("checkpoint", "refiner", "hires"):
        name = widgets.get(node_id, {}).get("ckpt_name")
        if name and name not in models:
            models.append(name)
    return {
        "positive_prompt": readable_prompt(widgets.get("positive", {}).get("text")),
        "models": models,
        # The reduction adds its LoRA nodes in name order.
        "loras": [
            w["lora_name"]
            for node_id, w in widgets.items()
            if node_id.startswith("lora_") and w.get("lora_name")
        ],
    }
