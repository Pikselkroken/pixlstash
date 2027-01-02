"""Rewrite an API graph into a face detailer *Detail face* can run.

A ComfyUI face detailing workflow finds the faces itself: the Impact Pack's
``FaceDetailer`` (and its ``Detailer (SEGS)`` family) takes a detector, crops
to each face, redraws the crop and pastes it back. Detail face already knows
the face. It sends one picture with the face's box as its mask, so a graph that
looks for faces of its own redraws whatever it finds.

So :func:`convert_to_face_detailer` keeps what draws the face, which is the
detailer's model, prompts, VAE and sampler settings, and builds the rest the
way the built-in detailers are built: ``InpaintCropImproved`` on the sent mask,
a sampler under that mask, ``InpaintStitchImproved`` back into the picture. The
detector, whatever made the first picture and whatever came after the detailer
(an upscale, a filter) go, since the copy starts from a finished picture and
must answer one of the same size.

A graph with no such node is converted to inpaint
(:func:`~pixlstash.services.inpaint_conversion.convert_to_inpaint`).

Not carried over, because Crop & Stitch has no equal of them: ``detailer_hook``,
``cycle``, an SDXL refiner, and the detector's own thresholds. A setting that
would change the prompt or the noise schedule is refused instead.
"""

from __future__ import annotations

import copy
import math
import re

from pixlstash.services.inpaint_conversion import (
    CROP_CLASS,
    CROP_WIDGETS,
    DEFAULT_TARGET,
    STITCH_CLASS,
    InpaintConversionRefused,
    _id_counter,
    convert_to_inpaint,
)
from pixlstash.services.operation_guide import SAVE_STEP, operation_guide
from pixlstash.services.workflow_declared_parameters import DECLARATION_KEY
from pixlstash.services.workflow_hash import WorkflowGraphError, is_link
from pixlstash.services.workflow_identity import DECLARED_TYPE_KEY, DETAILER
from pixlstash.services.workflow_io import is_picture_loader, resize_picture_input

# The Impact Pack's nodes that crop to a region, redraw it and paste it back.
# The AnimateDiff one redraws the frames of a video.
_DETAILER_RE = re.compile(
    r"^(FaceDetailer|DetailerForEach|MaskDetailer|SEGSDetailer)(?!.*AnimateDiff)"
)
# Its pipes: one wire that carries the model, the prompts and the VAE together.
_PIPE_INPUTS = ("detailer_pipe", "basic_pipe", "base_basic_pipe")
_UNPACK_RE = re.compile(r"^From(Basic|Detailer)Pipe(_v2|_SDXL)?$")
_UNPACKED = ("model", "clip", "vae", "positive", "negative")

# The most InpaintCropImproved takes.
_MAX_CROP_FACTOR = 100.0
_MAX_SIDE = 16384

_DRAWS_WITH = ("model", "vae", "positive", "negative")
_SAMPLES_WITH = ("seed", "steps", "cfg", "sampler_name", "scheduler", "denoise")
# The schedules the pack adds to ComfyUI's own list; KSampler has none of them.
_IMPACT_SCHEDULE_RE = re.compile(r"^(AYS |GITS\[|LTXV\[|OSS )")
# What the pack reads in a wildcard text that CLIPTextEncode would encode as
# words: a LoRA tag, a wildcard, a choice, a [CONCAT]-style mark, a break.
_WILDCARD_SYNTAX_RE = re.compile(r"<lora:|__|[{}\[\]]|\bBREAK\b")


def is_detailer(class_type: str) -> bool:
    """Whether a node of this class finds a region itself and redraws it."""
    return bool(_DETAILER_RE.match(class_type))


def convert_to_face_detailer(graph: dict) -> dict:
    """A copy of *graph* that redraws the face Detail face sends.

    *graph* is not modified. The copy says it is a face detailer
    (``DECLARED_TYPE_KEY``), and is checked against the steps ComfyUI shows for
    one (``operation_guide``), so no copy is made that the run would refuse.

    Raises:
        InpaintConversionRefused: The graph cannot be made one; ``reason`` says
            why.
    """
    nodes = {
        str(node_id): node
        for node_id, node in copy.deepcopy(graph).items()
        if isinstance(node, dict)
        and "class_type" in node
        and isinstance(node.get("inputs"), dict)
    }
    detailers = [i for i, node in nodes.items() if is_detailer(node["class_type"])]
    out = _from_detailer(nodes, detailers) if detailers else convert_to_inpaint(graph)
    out[DECLARED_TYPE_KEY] = DETAILER
    try:
        steps = operation_guide("face_detailer", out, lambda _name: None).steps
    except WorkflowGraphError as exc:
        raise InpaintConversionRefused(
            f"PixlStash cannot read this workflow's graph: {exc}"
        ) from exc
    for step in steps:
        if not step.done and step.id != SAVE_STEP:
            raise InpaintConversionRefused(
                f"It still needs a step PixlStash cannot do for it: {step.title}."
            )
    return out


def _from_detailer(nodes: dict, detailers: list[str]) -> dict:
    """The detailer graph that draws as the one of *detailers* for the face does."""
    _unpack_pipes(nodes)
    # A hand or a person detailer often stands beside the face's.
    chosen = [i for i in detailers if _looks_for_a_face(nodes, i)] or detailers
    if len(chosen) > 1:
        raise InpaintConversionRefused(
            f"It redraws the face in {len(chosen)} passes, and PixlStash can "
            "only convert one."
        )
    detailer = nodes[chosen[0]]
    cls, inputs = detailer["class_type"], detailer["inputs"]
    draws = {name: _read(nodes, chosen[0], name) for name in _DRAWS_WITH}
    samples = {name: inputs.get(name) for name in _SAMPLES_WITH}
    missing = [name for name, value in draws.items() if not is_link(value)]
    missing += [name for name, value in samples.items() if value is None]
    if missing:
        raise InpaintConversionRefused(
            f"PixlStash cannot find what its {cls} draws with: {', '.join(missing)}."
        )
    schedule = samples["scheduler"]
    if is_link(inputs.get("scheduler_func_opt")) or (
        isinstance(schedule, str) and _IMPACT_SCHEDULE_RE.match(schedule)
    ):
        raise InpaintConversionRefused(
            f"Its {cls} uses a scheduler only the Impact Pack has. Choose one "
            "ComfyUI's own KSampler has."
        )

    new_id = _id_counter(nodes)

    def add(class_type: str, title: str, **values) -> str:
        node_id = next(new_id)
        nodes[node_id] = {
            "class_type": class_type,
            "inputs": values,
            "_meta": {"title": title},
        }
        return node_id

    # Its wildcard text, where there is one, is the prompt of the face.
    wildcard = _read(nodes, chosen[0], "wildcard")
    if is_link(wildcard) or (isinstance(wildcard, str) and wildcard.strip()):
        if isinstance(wildcard, str) and _WILDCARD_SYNTAX_RE.search(wildcard):
            raise InpaintConversionRefused(
                f"The wildcard text of its {cls} uses the Impact Pack's own "
                "marks (a LoRA tag, a wildcard or a [mark]). Write it as plain text."
            )
        clip = _read(nodes, chosen[0], "clip")
        if not is_link(clip):
            raise InpaintConversionRefused(
                f"PixlStash cannot find what its {cls} draws with: clip."
            )
        draws["positive"] = [
            add("CLIPTextEncode", "Face prompt", text=wildcard, clip=clip),
            0,
        ]

    side = _target_side(inputs, factor := _crop_factor(nodes, chosen[0]))
    load = add("LoadImage", "Load Image", image="example.png")
    crop = add(
        CROP_CLASS,
        "Crop to the face + context",
        image=[load, 0],
        mask=[load, 1],
        **{
            **CROP_WIDGETS,
            "context_from_mask_extend_factor": factor,
            "output_target_width": side,
            "output_target_height": side,
        },
    )
    # What reads the picture the detailer was given (an edit model's
    # reference, a ControlNet's hint) reads the crop.
    pictures = _picture_links(nodes, inputs.get("image"))
    for node_id, node in nodes.items():
        if node_id != crop:
            for name, value in node["inputs"].items():
                if is_link(value) and value in pictures:
                    node["inputs"][name] = [crop, 1]

    model = add("DifferentialDiffusion", "Differential Diffusion", model=draws["model"])
    if inputs.get("inpaint_model") is True:
        masked = add(
            "InpaintModelConditioning",
            "Inpaint Model Conditioning",
            positive=draws["positive"],
            negative=draws["negative"],
            vae=draws["vae"],
            pixels=[crop, 1],
            mask=[crop, 2],
            noise_mask=True,
        )
        positive, negative, latent = [masked, 0], [masked, 1], [masked, 2]
    else:
        positive, negative = draws["positive"], draws["negative"]
        encoded = add("VAEEncode", "VAE Encode", pixels=[crop, 1], vae=draws["vae"])
        latent = [
            add(
                "SetLatentNoiseMask",
                "SetLatentNoiseMask",
                samples=[encoded, 0],
                mask=[crop, 2],
            ),
            0,
        ]
    sampler = add(
        "KSampler",
        "Redraw the face",
        model=[model, 0],
        positive=positive,
        negative=negative,
        latent_image=latent,
        **samples,
    )
    decode = add("VAEDecode", "VAE Decode", samples=[sampler, 0], vae=draws["vae"])
    stitch = add(
        STITCH_CLASS,
        "Stitch into the original",
        stitcher=[crop, 0],
        inpainted_image=[decode, 0],
    )
    save = add(
        "SaveImage", "Save Image", images=[stitch, 0], filename_prefix="FaceDetail"
    )

    kept = _upstream(nodes, save)
    for node_id in kept - {load, sampler}:
        other = nodes[node_id]["class_type"]
        if is_picture_loader(other):
            raise InpaintConversionRefused(
                f"Its model or prompt reads another picture ({other}), and "
                "Detail face sends only the one."
            )
        if "Sampler" in other and "latent_image" in nodes[node_id]["inputs"]:
            raise InpaintConversionRefused(
                f"Its model or prompt reads what another pass draws ({other}), "
                "which the copy would draw again on every run."
            )
    out = {node_id: node for node_id, node in nodes.items() if node_id in kept}
    if isinstance(samples["denoise"], (int, float)):
        out[DECLARATION_KEY] = [
            {
                "node": sampler,
                "input": "denoise",
                "name": "Redraw strength",
                "ask": True,
            }
        ]
    return out


def _read(nodes: dict, node_id: str, name: str):
    """The input *name* of a node, or of the pipe that brings it; ``None``
    where neither has it. A blank text is as none: an Edit pipe passes on."""
    seen = set()
    while node_id in nodes and node_id not in seen:
        seen.add(node_id)
        inputs = nodes[node_id]["inputs"]
        value = inputs.get(name)
        if value is not None and value != "":
            return value
        pipe = next((inputs[p] for p in _PIPE_INPUTS if is_link(inputs.get(p))), None)
        if pipe is None:
            return None
        node_id = pipe[0]
    return None


def _unpack_pipes(nodes: dict) -> None:
    """Point each wire out of a ``From…Pipe`` at what went into the pipe, so
    the model a LoRA is put after is the loader and not the pipe."""
    for node in nodes.values():
        for name, value in node["inputs"].items():
            seen = []
            while is_link(value) and value not in seen:
                seen.append(value)
                source, slot = value
                match = _UNPACK_RE.match(nodes.get(source, {}).get("class_type", ""))
                # The later versions hand the pipe itself on first.
                at = slot - 1 if match and match[2] else slot
                if not match or not 0 <= at < len(_UNPACKED):
                    break
                value = _read(nodes, source, _UNPACKED[at])
            if is_link(value):
                node["inputs"][name] = list(value)


def _looks_for_a_face(nodes: dict, detailer: str) -> bool:
    """Whether the detector that feeds *detailer* is a face one, by its file."""
    stack = [detailer]
    seen = set()
    while stack:
        node_id = stack.pop()
        if node_id in seen or node_id not in nodes:
            continue
        seen.add(node_id)
        inputs = nodes[node_id]["inputs"]
        if "face" in str(inputs.get("model_name", "")).lower():
            return True
        # The wires a detector comes in on. Never the picture: an earlier
        # detailer, with a detector of its own, may have drawn it.
        stack += [
            value[0]
            for name, value in inputs.items()
            if is_link(value)
            and (name in ("segs", "mask", *_PIPE_INPUTS) or "detector" in name)
        ]
    return False


def _number(value) -> float | None:
    """A typed number, or ``None`` for a wire and for one no size can be."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _crop_factor(nodes: dict, detailer: str) -> float:
    """How much wider than the face the crop is: the graph's own number."""
    inputs = nodes[detailer]["inputs"]
    segs = inputs.get("segs")
    places = [inputs]
    if is_link(segs) and segs[0] in nodes:
        places.append(nodes[segs[0]]["inputs"])
    for place in places:
        for name in ("bbox_crop_factor", "crop_factor"):
            value = _number(place.get(name))
            if value is not None and value >= 1:
                return min(value, _MAX_CROP_FACTOR)
    return CROP_WIDGETS["context_from_mask_extend_factor"]


def _target_side(inputs: dict, factor: float) -> int:
    """The side the detailer draws its crop at: ``guide_size`` is the face's
    or the crop's, whichever ``guide_size_for`` says, up to ``max_size``."""
    guide, top = _number(inputs.get("guide_size")), _number(inputs.get("max_size"))
    if guide is None or top is None:
        return DEFAULT_TARGET
    side = guide * factor if inputs.get("guide_size_for", True) is True else guide
    return max(64, int(min(side, top, _MAX_SIDE)) // 16 * 16)


def _picture_links(nodes: dict, link) -> list:
    """*link* and what it was before each resize, back to where it came from."""
    found = []
    while is_link(link) and link not in found:
        found.append(link)
        node = nodes.get(link[0])
        name = resize_picture_input(node["class_type"]) if node else None
        if name is None:
            break
        link = node["inputs"].get(name)
    return found


def _upstream(nodes: dict, start: str) -> set[str]:
    """*start* and every node it reads, directly or not."""
    seen: set[str] = set()
    stack = [start]
    while stack:
        node_id = stack.pop()
        if node_id in seen or node_id not in nodes:
            continue
        seen.add(node_id)
        stack += [v[0] for v in nodes[node_id]["inputs"].values() if is_link(v)]
    return seen
