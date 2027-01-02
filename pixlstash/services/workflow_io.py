"""What a ComfyUI workflow needs and produces, read from the graph alone.

No placeholder, no binding, no configuration: the save node, the picture inputs
and the prompts are found from node classes and wiring. Either serialisation
works, because detection runs over the reductions in
:mod:`pixlstash.services.workflow_hash`, which inline subgraphs and step through
reroutes on the UI side. A muted or bypassed node is dropped with its edges, so
prompts wired through a bypassed node are not found.

**Reports, never writes.** The document is not modified, and where the graph
admits more than one reading (two samplers wired to different prompts) the
ambiguity is reported and the prompts are left empty rather than guessed.

Prompts are found by following each guider's own ``positive`` / ``negative``
inputs upstream, through conditioning-only nodes (``ReferenceLatent``,
``ControlNetApplyAdvanced``, ...), to the text encoder that feeds them: a
``TextEncode`` class, or any node that takes ``clip`` and no conditioning, so
makes the conditioning itself (``MiniMaxH3ImageToVideo``). A path through
``ConditioningZeroOut`` carries no prompt: that is how a model without a
negative prompt is wired. A path that ends anywhere else is reported as not
found, never as no prompt.
"""

from __future__ import annotations

from dataclasses import dataclass

from pixlstash.services.comfyui_recipe_service import INPUT_IMAGE_FIELDS
from pixlstash.services.comfyui_service import SAVE_NODE_CLASSES
from pixlstash.services.workflow_hash import (
    ReducedNode,
    is_link,
    reduce_api_graph,
    reduce_ui_graph,
)
from pixlstash.utils.comfyui_utilities import (
    NEGATIVE_FIELDS,
    PROMPT_FIELDS,
    ZEROED_CONDITIONING_CLASSES,
    is_api_format,
)

_PROMPT_SIDES = ("positive", "negative")
# Where a node that makes the picture by itself keeps the prompt. Its ``text``
# is something else: the words to speak, or to write into the picture.
_OWN_PROMPT_FIELDS = ("prompt", "model.prompt")

# Conditioning nodes that do not put positive on output 0 and negative on 1.
_SIDE_OUTPUTS = {
    "LTXVReferenceAudio": {1: "positive", 2: "negative"},
    "WanInfiniteTalkToVideo": {1: "positive", 2: "negative"},
    "WanPhantomSubjectToVideo": {0: "positive", 1: "negative", 2: "negative"},
}
# ComfyUI's "If/Else Switch" and "Soft Switch" hand on either of these inputs.
_SWITCH_CLASSES = frozenset({"ComfySwitchNode", "ComfySoftSwitchNode"})
_SWITCH_INPUTS = ("on_true", "on_false")
# ComfyUI's conditioning nodes that take no text: a fixed or empty one (the
# Lotus depth step), or one made from a picture (an upscale, video or 3D step).
_WORDLESS_CLASSES = ZEROED_CONDITIONING_CLASSES | {
    "ConditioningEmpty",
    "Direct3DV3Conditioning",
    "Hunyuan3Dv2Conditioning",
    "Hunyuan3Dv2ConditioningMultiView",
    "LotusConditioning",
    "Pixal3DConditioning",
    "Pixal3DMultiViewConditioning",
    "RelayVSRConditioning",
    "SV3D_Conditioning",
    "SVD_img2vid_Conditioning",
    "SeedVR2Conditioning",
    "StableZero123_Conditioning",
    "StableZero123_Conditioning_Batched",
    "Trellis2Conditioning",
    "TripoSplatConditioning",
}


def prompt_field(inputs: dict, fields: tuple[str, ...] = PROMPT_FIELDS) -> str | None:
    """The first of *fields* that *inputs* holds as a string or a link."""
    return next(
        (
            name
            for name in fields
            if isinstance(inputs.get(name), str) or is_link(inputs.get(name))
        ),
        None,
    )


# Loaders the name rule below misses.
_PICTURE_INPUT_CLASSES = frozenset(INPUT_IMAGE_FIELDS) | {
    "PixlStashPictureLoader",
    "Image Load",
}


# The input a picture loader reads its picture from, where it is not ``image``.
PICTURE_INPUT_FIELDS: dict[str, tuple[str, ...]] = {
    **INPUT_IMAGE_FIELDS,
    "PixlStashPictureLoader": ("picture_ids",),
    "Image Load": ("image_path",),
}


def is_picture_loader(class_type: str) -> bool:
    """True for a node that loads the picture a run starts from."""
    return (
        "loadimage" in class_type.lower().replace(" ", "")
        or class_type in _PICTURE_INPUT_CLASSES
    )


def picture_fields(class_type: str) -> tuple[str, ...]:
    """The inputs of a picture loader that name its picture."""
    return PICTURE_INPUT_FIELDS.get(class_type, ("image",))


def api_graph(document: dict) -> dict | None:
    """The API-format graph in *document*, or ``None`` for a UI-format file.

    Which serialisation a document is in is :func:`is_api_format`'s question
    and no caller's: it honours the ``last_node_id`` / ``last_link_id`` hints
    ComfyUI writes as well as the ``nodes`` / ``links`` arrays, where a check
    for ``nodes`` alone reads a truncated editor export as an API graph and
    walks it as a flat map (#1482).

    The import dialog stores an embedded prompt chunk as ``{"prompt": graph}``,
    and **the envelope is not the graph**: a hint left on the outside of one
    says nothing about what it wraps, so the wrapped graph is what is sniffed.
    """
    if not isinstance(document, dict):
        return None
    wrapped = document.get("prompt")
    if isinstance(wrapped, dict):
        return wrapped if is_api_format(wrapped) else None
    return document if is_api_format(document) else None


def with_converted_graph(workflow: dict, graph: dict | None) -> dict:
    """*workflow*, or the API *graph* ComfyUI converted it into (#1530).

    What every reader that runs or parameterises a stored workflow goes
    through, whether the conversion sits beside a file or in a hub row, so a
    converted editor workflow reads as the API graph it now has. PixlStash's
    own keys (output choice) are the workflow's and carry over; not the
    bindings, which are paths into the editor structure and would suppress
    detection on the API graph and fill nothing.
    """
    if api_graph(workflow) is not None or graph is None:
        return workflow
    own = {
        k: v
        for k, v in workflow.items()
        if str(k).startswith("pixlstash_") and k != "pixlstash_bindings"
    }
    # The workflow's own keys last: they win over anything the conversion carried.
    return {**graph, **own}


@dataclass(frozen=True)
class WorkflowIO:
    """The detected inputs and outputs of one workflow, as node ids.

    Node ids are the graph's own: an API id (``"9"``, ``"75:61"``) or a UI id
    namespaced by its subgraph instances the same way.
    """

    save_nodes: tuple[str, ...] = ()
    picture_inputs: tuple[str, ...] = ()
    # The class of each picture input, in the same order.
    picture_input_classes: tuple[str, ...] = ()
    # Every encoder that carries the positive prompt. Several of them are one
    # prompt when they carry the same one (see ``positive_one_prompt``).
    positive_prompts: tuple[str, ...] = ()
    negative_prompts: tuple[str, ...] = ()
    # Whether ``positive_prompts`` is one prompt, so a caption fills it.
    positive_one_prompt: bool = False
    ambiguities: tuple[str, ...] = ()

    @property
    def valid(self) -> bool:
        """A workflow with a save node produces something PixlStash can import."""
        return bool(self.save_nodes)

    @property
    def workflow_type(self) -> str:
        """``i2i`` when the workflow takes a picture, ``t2i`` otherwise."""
        return "i2i" if self.picture_inputs else "t2i"

    @property
    def positive_prompt_nodes(self) -> tuple[str, ...]:
        """The encoders of the one positive prompt, or ``()`` when there is not one.

        Every one of them is written, read and captioned together: they carry
        the same prompt, so a caption fills each (``workflow_bindings``).
        """
        return self.positive_prompts if self.positive_one_prompt else ()


def detect_workflow_io(document: dict) -> WorkflowIO:
    """Detect the save node, picture inputs and prompts of *document*.

    Args:
        document: A workflow in UI format (``{"nodes": [...], "links": ...}``)
            or API format (``{node_id: {"class_type", "inputs"}}``).

    Returns:
        What was found, with any ambiguity described in ``ambiguities``.

    Raises:
        WorkflowGraphError: The document cannot be read as a graph.
    """
    graph = api_graph(document)
    if graph is None and isinstance(document, dict):
        nodes = reduce_ui_graph(document)
    else:
        nodes = reduce_api_graph(graph)

    # Output collection (_extract_output_node_ids) takes an explicit choice
    # first, whatever its class, and falls back to the save classes.
    chosen = document.get("pixlstash_output_nodes") or document.get(
        "pixlstash_output_node"
    )
    if chosen is not None:
        chosen = {
            str(key) for key in (chosen if isinstance(chosen, list) else [chosen])
        }
        save_nodes = sorted(key for key in nodes if key in chosen)
    else:
        save_nodes = sorted(
            key for key, node in nodes.items() if node.class_type in SAVE_NODE_CLASSES
        )
    # ponytail: name rule plus a known-class list; a loader named otherwise is
    # not found, and its image field shows as a parameter (#1306) rather than
    # an input. Typing loaders from object_info would find it.
    picture_inputs = sorted(
        key for key, node in nodes.items() if is_picture_loader(node.class_type)
    )
    ambiguities = []
    if len(save_nodes) > 1:
        ambiguities.append(f"{len(save_nodes)} save nodes: {', '.join(save_nodes)}")
    if len(picture_inputs) > 1:
        ambiguities.append(
            f"{len(picture_inputs)} picture inputs: {', '.join(picture_inputs)}"
        )

    readings = {}
    for guider_id in _guiders(nodes):
        reading = tuple(_prompts_for(nodes, guider_id, side) for side in _PROMPT_SIDES)
        # A sampler that reads no words at all, such as one that makes the
        # depth map, does not disagree with the one that reads the prompt.
        if reading != ((), ()):
            readings[guider_id] = reading
    positive: tuple[str, ...] = ()
    negative: tuple[str, ...] = ()
    one_positive = False
    # Two stages with an encoder each (SDXL's base and refiner) read one prompt
    # when those encoders carry the same one.
    distinct = {
        tuple(
            ids and frozenset(_prompt_source(nodes, graph, key) or key for key in ids)
            for ids in reading
        )
        for reading in readings.values()
    }
    if len(distinct) > 1:
        ambiguities.append(
            f"{len(readings)} samplers read different prompts: "
            f"{', '.join(sorted(readings))}"
        )
    elif distinct:
        sides = {
            side: None if None in ids else tuple(sorted(set().union(*ids)))
            for side, ids in zip(_PROMPT_SIDES, zip(*readings.values()))
        }
        for side, ids in sides.items():
            if ids is None:
                ambiguities.append(f"{side} prompt not found")
                sides[side] = ()
            elif len(ids) > 1 and not _one_prompt(nodes, graph, ids):
                ambiguities.append(f"{len(ids)} {side} prompts: {', '.join(ids)}")
        positive, negative = sides["positive"], sides["negative"]
        one_positive = _one_prompt(nodes, graph, positive)
    elif own := _own_prompts(nodes, graph or {}, save_nodes):
        # No sampler reads a prompt, so nothing else says which one is the
        # picture's: several that differ are left alone.
        one_positive = _one_prompt(nodes, graph, own)
        if one_positive:
            positive = own
            negative = tuple(
                key
                for key in own
                if prompt_field(graph[key]["inputs"], NEGATIVE_FIELDS)
            )
        else:
            ambiguities.append(
                f"{len(own)} nodes hold a different prompt: {', '.join(own)}"
            )

    return WorkflowIO(
        save_nodes=tuple(save_nodes),
        picture_inputs=tuple(picture_inputs),
        picture_input_classes=tuple(nodes[key].class_type for key in picture_inputs),
        positive_prompts=positive,
        negative_prompts=negative,
        positive_one_prompt=one_positive and bool(positive),
        ambiguities=tuple(ambiguities),
    )


def _own_prompts(
    nodes: dict[str, ReducedNode], graph: dict, save_nodes: list[str]
) -> tuple[str, ...]:
    """The nodes behind *save_nodes* that take the prompt themselves.

    A paid node turns words into a picture in one step, with no encoder and no
    sampler: its prompt is an input of its own. What writes that prompt, such
    as a language model, has a prompt too, but not the picture's, so the walk
    does not go up the link that feeds one. Nor does it go up a conditioning
    link: a sampler that reads no words had them zeroed on the way.
    """
    found = set()
    seen = set()
    stack = list(save_nodes)
    while stack:
        key = stack.pop()
        if key in seen or key not in nodes:
            continue
        seen.add(key)
        if prompt_field(graph.get(key, {}).get("inputs") or {}, _OWN_PROMPT_FIELDS):
            found.add(key)
        stack.extend(
            source
            for name, source, _slot in nodes[key].inputs
            if name not in PROMPT_FIELDS
            and name not in NEGATIVE_FIELDS
            and not _is_conditioning_input(name)
        )
    return tuple(sorted(found))


def _one_prompt(
    nodes: dict[str, ReducedNode], graph: dict | None, ids: tuple[str, ...]
) -> bool:
    """Whether the encoders *ids* carry one and the same prompt.

    They do when each reads its prompt from the same link (one primitive
    feeding several encoders), or each holds the same literal text. Encoders
    that read different prompts, or whose prompt is unknown (a UI-format
    literal, which is not in the reduced graph), are not one: the caller
    reports them as ambiguous and fills none. Nothing is picked.
    """
    if len(ids) < 2:
        return len(ids) == 1
    sources = {_prompt_source(nodes, graph, node_id) for node_id in ids}
    return len(sources) == 1 and None not in sources


def _prompt_source(
    nodes: dict[str, ReducedNode], graph: dict | None, node_id: str
) -> tuple | None:
    """Where one encoder's prompt comes from: its link, or its own text.

    With it goes the negative of an encoder that makes both sides, so two of
    them count as one only when they agree on both.

    ``None`` when it holds no prompt under a prompt field. The text of a literal
    is read from the API graph only; the reduced node keeps prompt text out.
    """
    node = nodes[node_id]
    links = {name: (source, slot) for name, source, slot in node.inputs}
    literals = ((graph or {}).get(node_id) or {}).get("inputs") or {}

    def source(fields: tuple[str, ...]) -> tuple | None:
        for name in fields:
            if name in links:
                return ("link", *links[name])
            if isinstance(literals.get(name), str):
                return ("text", literals[name])
        return None

    prompt = source(PROMPT_FIELDS)
    return prompt and (prompt, source(NEGATIVE_FIELDS))


def _is_conditioning_input(name: str) -> bool:
    return name in (*_PROMPT_SIDES, "cond1", "cond2") or "conditioning" in name


def _switched(node: ReducedNode) -> list[tuple[str, int]]:
    """What a switch hands on, one way or the other; ``[]`` for another node."""
    if node.class_type not in _SWITCH_CLASSES:
        return []
    return [
        (source, slot) for name, source, slot in node.inputs if name in _SWITCH_INPUTS
    ]


def _prompt_inputs(node: ReducedNode) -> dict[str, tuple[str, int]]:
    """A guider's prompt inputs by side. ``BasicGuider`` has one, unnamed.

    ``DualCFGGuider`` calls the prompt ``cond1``. The words to keep away are
    on ``cond2``, which ComfyUI marks as the negative one; its ``negative``
    can hold the positive text again (HiDream E1.1).
    """
    inputs = {name: (source, slot) for name, source, slot in node.inputs}
    if node.class_type == "DualCFGGuider":
        names = {"cond1": "positive", "cond2": "negative"}
        return {side: inputs[name] for name, side in names.items() if name in inputs}
    if "positive" not in inputs and node.class_type.endswith("Guider"):
        if "conditioning" in inputs:
            return {"positive": inputs["conditioning"]}
    return {side: inputs[side] for side in _PROMPT_SIDES if side in inputs}


def _guiders(nodes: dict[str, ReducedNode]) -> list[str]:
    """Nodes that take prompts and hand on something other than conditioning.

    ``ControlNetApplyAdvanced`` takes ``positive`` too, but its outputs feed a
    sampler's conditioning inputs; a sampler's or guider's never do.
    """
    feeds_conditioning = {
        source
        for node in nodes.values()
        for name, source, _slot in node.inputs
        if _is_conditioning_input(name)
    }
    return sorted(
        key
        for key, node in nodes.items()
        if _prompt_inputs(node) and key not in feeds_conditioning
    )


def _encodes_text(node: ReducedNode) -> bool:
    """A node that takes ``clip`` and no conditioning makes the conditioning."""
    names = [name for name, _source, _slot in node.inputs]
    return "clip" in names and not any(map(_is_conditioning_input, names))


def _prompts_for(
    nodes: dict[str, ReducedNode], guider_id: str, side: str
) -> tuple[str, ...] | None:
    """The text encoders reached from one side of a guider, sorted.

    ``None`` when a path ends somewhere that is neither an encoder nor
    conditioning without words: the prompt is unknown, not absent.
    """
    start = _prompt_inputs(nodes[guider_id]).get(side)
    found = set()
    pending = [start] if start else []
    seen = set()
    while pending:
        key, slot = pending.pop()
        if (key, slot) in seen:
            continue
        seen.add((key, slot))
        node = nodes.get(key)
        if node is None:
            return None
        if "TextEncode" in node.class_type or _encodes_text(node):
            found.add(key)
            continue
        if node.class_type in _WORDLESS_CLASSES:
            continue
        by_name = {name: (source, s) for name, source, s in node.inputs}
        if "positive" in by_name and "negative" in by_name:
            # Conditioning nodes (ControlNetApplyAdvanced) emit positive on slot
            # 0 and negative on 1. A node that also takes a model is a sampler
            # from a pack (KSampler (Efficient)) with its own output layout.
            outputs = dict(enumerate(() if "model" in by_name else _PROMPT_SIDES))
            side_out = _SIDE_OUTPUTS.get(node.class_type, outputs).get(slot)
            if side_out is None:
                return None
            pending.append(by_name[side_out])
            continue
        upstream = _switched(node) or [
            (source, s)
            for name, source, s in node.inputs
            if _is_conditioning_input(name)
        ]
        if not upstream:
            return None
        pending.extend(upstream)
    return tuple(sorted(found))
