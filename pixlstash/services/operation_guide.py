"""What a ComfyUI graph still lacks before an operation can use it.

The ComfyUI-PixlStash pack shows these steps beside the graph after *Clone &
edit*, ticked as they are wired. They are worked out here, from the functions
that say what a workflow is (``workflow_identity``), so a step that reads done
in ComfyUI is done by the same rule the operation's page applies: were every
step done and the graph still read as another kind, :func:`operation_guide`
adds the step that says so.

Each guide is one entry of the Guide's *Build your own workflows*
(``frontend/src/guide/catalogue.js``); :data:`GUIDE_TASKS` names it.

Pure functions only. A filename's model family is the caller's to resolve.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from pixlstash.services.comfyui_service import SAVE_NODE_CLASSES
from pixlstash.services.workflow_hash import (
    ReducedNode,
    WorkflowGraphError,
    reduce_api_graph,
)
from pixlstash.services.workflow_identity import (
    CHECKPOINT_WIDGETS,
    MASK_NODES,
    OUTPAINT_PAD,
    draws_sheet_layout,
    fed_by_picture,
    reduced_workflow_type,
    reference_input_count,
    reference_nodes,
    sampler_starts,
    saves_video,
    starts_empty,
)
from pixlstash.services.workflow_io import is_picture_loader
from pixlstash.services.workflow_parameters import size_inputs

# Each operation's entry in the Guide's concept below.
GUIDE_CONCEPT = "build-workflows"
GUIDE_TASKS = {
    "character_sheet": "character-sheet-workflow",
    "object_sheet": "item-sheet-workflow",
    "img2img": "image-to-image",
    "inpaint": "inpaint",
    "outpaint": "outpaint",
    "face_detailer": "face-detailer",
}

# The model families a sheet can be drawn on, and those of them that keep the
# person in a reference picture. The client's own lists
# (``frontend/src/utils/workflowOperations.js``); a test holds them together.
SHEET_FAMILIES = frozenset(
    {"moss_image", "krea2", "qwen", "flux2", "minimax_h3", "minimax_h3_image"}
)
REFERENCE_FAMILIES = SHEET_FAMILIES - {"moss_image", "krea2"}

# A mask on its own: no picture input.
_MASK_LOADER = "LoadImageMask"
# The id of the last step. Whether a canvas is saved is ComfyUI's to know.
SAVE_STEP = "save"

_NODE_NAMES = {
    "LoadImage": "Load Image",
    "PixlStashPictureLoader": "PixlStash Picture Loader",
    "ImagePadForOutpaint": "Pad Image for Outpainting",
    "InpaintModelConditioning": "Inpaint Model Conditioning",
    "SetLatentNoiseMask": "Set Latent Noise Mask",
    "VAEEncodeForInpaint": "VAE Encode (for Inpainting)",
}

_TYPE_WORDS = {
    "txt2img": "a Text to Image",
    "img2img": "an Image to Image",
    "inpaint": "an Inpaint",
    "outpaint": "an Outpaint",
    "upscale": "an Upscale",
    "video": "a Video",
}


@dataclass(frozen=True)
class GuideStep:
    """One thing to do in ComfyUI, and whether the graph has it."""

    id: str
    title: str
    text: str
    done: bool = False
    #: The node the step is about, marked on the canvas while it is the next.
    node_id: Optional[str] = None
    #: The few words on that mark.
    hint: str = ""
    #: The output and the input to join, where the step is one wire.
    wire_from: str = ""
    wire_to: str = ""


@dataclass(frozen=True)
class OperationGuide:
    """The steps of one operation over one graph."""

    label: str
    title: str
    steps: list[GuideStep] = field(default_factory=list)


class _Graph:
    """One graph, reduced once, with the lookups the steps share."""

    def __init__(self, graph: dict):
        self.raw = {
            str(node_id): node
            for node_id, node in graph.items()
            if isinstance(node, dict) and "class_type" in node
        }
        # A canvas with nothing on it is the start of a workflow, not an error.
        self.nodes: dict[str, ReducedNode] = (
            reduce_api_graph(self.raw) if self.raw else {}
        )
        self.type = reduced_workflow_type(self.nodes)
        self.loaders = self.of(
            lambda cls: is_picture_loader(cls) and cls != _MASK_LOADER
        )

    @property
    def loader_name(self) -> str:
        """What the canvas calls the node that loads the picture."""
        return self.name(self.loaders[0]) if self.loaders else "Load Image"

    def of(self, wanted: Callable[[str], bool]) -> list[str]:
        return [i for i, node in self.nodes.items() if wanted(node.class_type)]

    def first(self, wanted: Callable[[str], bool]) -> Optional[str]:
        return next(iter(self.of(wanted)), None)

    def name(self, node_id: str) -> str:
        cls = self.nodes[node_id].class_type
        return _NODE_NAMES.get(cls, cls)

    def reads_marking(self, node_id: str) -> bool:
        """Whether *node_id*'s ``mask`` comes from what was marked: the MASK of
        a picture loader, or a ``LoadImageMask`` of the alpha channel."""
        stack = [link for link in self.nodes[node_id].inputs if link[0] == "mask"]
        seen = set()
        while stack:
            _name, source, slot = stack.pop()
            if (source, slot) in seen or source not in self.nodes:
                continue
            seen.add((source, slot))
            cls = self.nodes[source].class_type
            if cls == _MASK_LOADER:
                inputs = self.raw[source].get("inputs") or {}
                if inputs.get("channel") == "alpha":
                    return True
            elif is_picture_loader(cls):
                if slot == 1:
                    return True
            else:
                stack.extend(self.nodes[source].inputs)
        return False


def guide_path(operation: str) -> str:
    """Where the Guide's entry for *operation* is in PixlStash's own pages."""
    return f"/guide/{GUIDE_CONCEPT}?view=docs&task={GUIDE_TASKS[operation]}"


def operation_guide(
    operation: str, graph: dict, family_of_model: Callable[[str], Optional[str]]
) -> OperationGuide:
    """The steps that make *graph* a workflow for *operation*.

    *family_of_model* answers the base-model family of a model file's name, or
    ``None``.

    Raises:
        WorkflowGraphError: *graph* is not a readable API-format graph.
    """
    label, title, made_of, wanted = _GUIDES[operation]
    g = _Graph(graph)
    steps = [*_in_the_way(operation, g), *made_of(g, family_of_model)]
    if not any(node.class_type in SAVE_NODE_CLASSES for node in g.nodes.values()):
        steps.append(
            GuideStep(
                "saver",
                "End it with Save Image",
                "A graph that only previews gives PixlStash nothing to keep.",
            )
        )
    if all(step.done for step in steps) and g.type not in wanted:
        steps.append(
            GuideStep(
                "type",
                f"Make it read as {label}",
                f"PixlStash reads this graph as {_TYPE_WORDS.get(g.type, 'no known')} "
                "workflow. The guide says what each kind needs.",
            )
        )
    steps.append(
        GuideStep(
            SAVE_STEP,
            "Save it",
            f"It goes back to PixlStash. Then tick it on the {label} page.",
        )
    )
    return OperationGuide(label=label, title=title, steps=steps)


def _in_the_way(operation: str, g: _Graph) -> list[GuideStep]:
    """A step for each kind of node that makes the graph read as another kind."""
    unwanted: list[tuple[Callable[[str], bool], str]] = [(saves_video, "video")]
    if operation != "outpaint":
        unwanted.append((lambda cls: cls == OUTPAINT_PAD, "outpaint"))
    if operation in ("img2img", "character_sheet", "object_sheet"):
        unwanted.append((lambda cls: cls in MASK_NODES, "inpaint"))
    steps = []
    for wanted, kind in unwanted:
        node_id = g.first(wanted)
        if node_id is None:
            continue
        steps.append(
            GuideStep(
                f"remove-{kind}",
                "Save a picture, not a video"
                if kind == "video"
                else f"Take out {g.name(node_id)}",
                f"With {g.name(node_id)} in it, PixlStash reads this as "
                f"{_TYPE_WORDS[kind]} workflow."
                + (
                    " End the graph with Save Image instead." if kind == "video" else ""
                ),
                node_id=node_id,
                hint="take this out",
            )
        )
    return steps


def _one_picture(g: _Graph) -> GuideStep:
    spare = g.loaders[1] if len(g.loaders) > 1 else None
    return GuideStep(
        "picture",
        "Load one picture",
        "Take the others out: the Edit tab fills one picture input."
        if spare
        else "Add one Load Image node. PixlStash puts your picture in it.",
        done=len(g.loaders) == 1,
        node_id=spare,
        hint="keep only one of these" if spare else "",
    )


def _inpaint_steps(g: _Graph, _family) -> list[GuideStep]:
    masked = g.of(lambda cls: cls in MASK_NODES)
    wired = [node_id for node_id in masked if g.reads_marking(node_id)]
    to_wire = next(iter(masked), None)
    into = g.name(to_wire) if to_wire else "Set Latent Noise Mask"
    return [
        _one_picture(g),
        GuideStep(
            "mask-node",
            "Add Set Latent Noise Mask after VAE Encode",
            "VAE Encode (for Inpainting) or Inpaint Model Conditioning works too.",
            done=bool(masked),
            node_id=g.first(lambda cls: cls == "VAEEncode"),
            hint="add it after this",
        ),
        GuideStep(
            "mask-wire",
            "Wire the mask into it",
            f"Your marking arrives as the MASK of {g.loader_name}. Wire it into "
            f"{into}.",
            done=bool(wired),
            node_id=to_wire,
            hint="wire the mask here",
            wire_from=f"{g.loader_name} MASK",
            wire_to="mask",
        ),
    ]


def _face_detailer_steps(g: _Graph, family) -> list[GuideStep]:
    picture, node, wire = _inpaint_steps(g, family)
    return [
        picture,
        GuideStep(
            node.id,
            "Redraw the face under a mask",
            "Add Set Latent Noise Mask after VAE Encode. Inpaint Crop before it "
            "works on the face alone, at full size.",
            done=node.done,
            node_id=node.node_id,
            hint=node.hint,
        ),
        GuideStep(
            wire.id,
            wire.title,
            f"The face's box arrives as the MASK of {g.loader_name}. Wire it into "
            "the mask, or into Inpaint Crop.",
            done=wire.done,
            node_id=wire.node_id,
            hint=wire.hint,
            wire_from=wire.wire_from,
            wire_to=wire.wire_to,
        ),
    ]


def _outpaint_steps(g: _Graph, _family) -> list[GuideStep]:
    pads = g.of(lambda cls: cls == OUTPAINT_PAD)
    pad = next(iter(pads), None)
    # A run writes the extension only into a pad the picture reaches directly.
    direct = any(
        name == "image" and source in g.loaders and slot == 0
        for node_id in pads
        for name, source, slot in g.nodes[node_id].inputs
    )
    masked = any(
        source in pads and slot == 1
        for node in g.nodes.values()
        for _name, source, slot in node.inputs
    )
    return [
        _one_picture(g),
        GuideStep(
            "pad-node",
            "Add Pad Image for Outpainting",
            "Leave its sides at 0: a run writes how far you dragged each edge.",
            done=bool(pads),
            node_id=next(iter(g.loaders), None),
            hint="add the pad after this",
        ),
        GuideStep(
            "pad-wire",
            "Wire the picture straight into it",
            "With nothing between: a pad behind a resize is not used.",
            done=direct,
            node_id=pad,
            hint="wire the picture here",
            wire_from=f"{g.loader_name} IMAGE",
            wire_to="image",
        ),
        GuideStep(
            "pad-mask",
            "Inpaint the new area through the pad's mask",
            "Wire the MASK of the pad into Inpaint Model Conditioning or Set "
            "Latent Noise Mask.",
            done=masked,
            node_id=pad,
            hint="use this mask",
            wire_from="Pad Image MASK",
            wire_to="mask",
        ),
    ]


def _img2img_steps(g: _Graph, _family) -> list[GuideStep]:
    encoders = g.of(lambda cls: cls == "VAEEncode")
    fed = [node_id for node_id in encoders if fed_by_picture(node_id, g.nodes)]
    used = any(
        source in fed
        for node in g.nodes.values()
        for _name, source, _slot in node.inputs
    )
    return [
        _one_picture(g),
        GuideStep(
            "encode",
            "Wire the picture into VAE Encode",
            "That is what makes PixlStash read it as Image to Image.",
            done=bool(fed),
            node_id=next(iter(encoders), None) or next(iter(g.loaders), None),
            hint="wire the picture here" if encoders else "add VAE Encode after this",
            wire_from=f"{g.loader_name} IMAGE",
            wire_to="pixels",
        ),
        GuideStep(
            "encode-used",
            "Start the sampler from it",
            "Wire VAE Encode into the sampler's latent, or into an edit model's "
            "Reference Latent.",
            done=used,
            node_id=next(iter(fed), None),
            hint="wire this on",
            wire_from="VAE Encode LATENT",
            wire_to="latent_image",
        ),
    ]


def _sheet_canvas(g: _Graph) -> list[GuideStep]:
    """A sheet's canvas: an empty latent, at a size PixlStash can set."""
    starts = sampler_starts(g.nodes)
    wrong = next(
        (sampler for sampler, at in starts if not starts_empty(at, g.nodes)), None
    )
    sizes = size_inputs(g.raw)
    typed = {
        name
        for node_id, name in sizes
        if isinstance(g.raw[node_id]["inputs"][name], (int, float))
    }
    return [
        GuideStep(
            "canvas",
            "Start the sampler from an empty latent",
            "A sheet is drawn on a canvas of its own, not over a picture.",
            done=bool(starts) and wrong is None,
            node_id=wrong or g.first(lambda cls: "Sampler" in cls),
            hint="wire an empty latent here",
            wire_from="Empty Latent LATENT",
            wire_to="latent_image",
        ),
        GuideStep(
            "size",
            "Type the width and height in",
            "Wired in from another node, PixlStash cannot set them.",
            done={"width", "height"} <= typed,
            node_id=g.first(lambda cls: bool(re.search(r"Empty.*Latent", cls)))
            or next((node_id for node_id, _name in sizes), None),
            hint="type the size here",
        ),
    ]


def _sheet_family(g: _Graph, family_of_model) -> tuple[Optional[str], Optional[str]]:
    """``(the base model's loader, its family)``, FLUX.2 only as Klein."""
    for node_id, node in g.raw.items():
        for widget, value in (node.get("inputs") or {}).items():
            if widget not in CHECKPOINT_WIDGETS or not isinstance(value, (str, int)):
                continue
            family = family_of_model(str(value))
            if family == "flux2" and "klein" not in str(value).lower():
                family = None
            return node_id, family
    return None, None


def _character_sheet_steps(g: _Graph, family_of_model) -> list[GuideStep]:
    loader, family = _sheet_family(g, family_of_model)
    # An edit model's encoder with no picture on it draws from words alone.
    from_picture = bool(g.loaders) and (
        bool(reference_nodes(g.nodes)) or g.type == "img2img"
    )
    if from_picture:
        kind = [
            GuideStep(
                "reference",
                "Wire the picture into a reference input",
                "Reference Latent, or the image input of the edit model's text "
                "encoder. Not into the sampler's latent.",
                done=reference_input_count(g.nodes) > 0,
                node_id=next(iter(reference_nodes(g.nodes) or g.loaders), None),
                hint="the picture goes in as a reference",
                wire_from=f"{g.loader_name} IMAGE",
                wire_to="image",
            ),
            GuideStep(
                "model",
                "Load a model that keeps the person",
                "Qwen-Image Edit, FLUX.2 Klein, MiniMax H3 or MiniMax H3 Image.",
                done=family in REFERENCE_FAMILIES,
                node_id=loader,
                hint="choose another model",
            ),
        ]
    else:
        kind = [
            GuideStep(
                "model",
                "Encode the prompt with Layout Text Encode",
                "The PixlStash node draws each panel in its place on any model. "
                "MOSS-Image, Krea 2, Qwen-Image, FLUX.2 Klein and MiniMax H3 do "
                "without it.",
                done=draws_sheet_layout(g.nodes) or family in SHEET_FAMILIES,
                node_id=g.first(lambda cls: cls.startswith("CLIPTextEncode")),
                hint="put Layout Text Encode here",
            )
        ]
    return [*_sheet_canvas(g), *kind]


def _object_sheet_steps(g: _Graph, family_of_model) -> list[GuideStep]:
    loader, family = _sheet_family(g, family_of_model)
    steps = []
    if g.loaders and (reference_nodes(g.nodes) or g.type == "img2img"):
        steps.append(
            GuideStep(
                "remove-picture",
                "Take the picture out",
                "Outfit, location and prop sheets are drawn from words alone.",
                # A reference input with no picture on it changes nothing.
                done=g.type == "txt2img" and not reference_input_count(g.nodes),
                node_id=next(iter(g.loaders), None),
                hint="take this out",
            )
        )
    steps += _sheet_canvas(g)
    if draws_sheet_layout(g.nodes):
        steps.append(
            GuideStep(
                "remove-layout",
                "Take out Layout Text Encode",
                "It draws character sheets only. Use CLIP Text Encode.",
                node_id=g.first(lambda cls: cls == "PixlStashLayoutTextEncode"),
                hint="take this out",
            )
        )
    steps.append(
        GuideStep(
            "model",
            "Load a model that draws objects",
            "Krea 2, Qwen-Image, FLUX.2 Klein, MiniMax H3 or MiniMax H3 Image. "
            "PixlStash knows it by its base model on the Models shelf.",
            done=family in SHEET_FAMILIES - {"moss_image"},
            node_id=loader,
            hint="choose another model",
        )
    )
    return steps


# Each operation's words, the steps that make it, and the kinds it may read as.
_GUIDES = {
    "character_sheet": (
        "Character sheet",
        "Make a Character sheet workflow",
        _character_sheet_steps,
        ("txt2img", "img2img"),
    ),
    "object_sheet": (
        "Object sheet",
        "Make an Object sheet workflow",
        _object_sheet_steps,
        ("txt2img",),
    ),
    "img2img": (
        "Image to Image",
        "Make an Image to Image workflow",
        _img2img_steps,
        ("img2img",),
    ),
    "inpaint": ("Inpaint", "Make an Inpaint workflow", _inpaint_steps, ("inpaint",)),
    "outpaint": (
        "Outpaint",
        "Make an Outpaint workflow",
        _outpaint_steps,
        ("outpaint",),
    ),
    # Its copy says it is a detailer, which counts once it inpaints.
    "face_detailer": (
        "Face detailer",
        "Make a Face detailer workflow",
        _face_detailer_steps,
        ("inpaint",),
    ),
}

__all__ = [
    "GUIDE_CONCEPT",
    "GUIDE_TASKS",
    "GuideStep",
    "OperationGuide",
    "SAVE_STEP",
    "WorkflowGraphError",
    "guide_path",
    "operation_guide",
]
