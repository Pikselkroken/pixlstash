"""What a workflow card is, and which cards stack, derived from a stored graph.

``workflow_hash`` gives a graph three content keys: topology, structural
(called a **variant** in new code) and instance. None of them is what a person
means by "a workflow" (user plan §2), so this module derives the two that are:

* **workflow_key** - the card. The topology plus every non-LoRA model slot
  (checkpoint, VAE, UNET, CLIP) and every LoRA slot marked *structural*. A
  different checkpoint is a different workflow; a character LoRA, marked
  *recipe*, is not. The structural hash alone would give every character LoRA
  its own card, and the topology alone would merge checkpoints.
* **core_hash** - the automatic stack. The topology with plumbing,
  post-processing and (by default) LoRA loaders removed and the edges re-wired
  through them, so "adds a face detailer" and "differs only in checkpoint"
  stack by construction.

Everything here reads the **stored document** (``workflow_recipe_graph``,
rendered by :func:`workflow_hash.structural_document`), whose assets are opaque
references. That is what lets the backfill run over the hub alone, with no
picture rescan, and what keeps a forgotten model name forgotten: a slot names
its model by reference, never by filename.

Pure functions only. No schema, no I/O; the marks this module guesses are
frozen into the hub by the caller the first time a slot is seen.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Collection, Optional

from pixlstash.services.comfyui_recipe_service import (
    INPUT_IMAGE_FIELDS,
    LORA_DIGEST_FIELD_RE,
    LORA_FILENAME_FIELD_RE,
)
from pixlstash.services.workflow_hash import (
    ReducedNode,
    WorkflowGraphError,
    _digest,
    asset_reference,
    drop_widgets,
    graph_key,
    is_link,
    node_labels,
    normalized_filename,
    reduce_api_graph,
)
from pixlstash.services.workflow_io import is_picture_loader
from pixlstash.utils.adapter_header import FILE_CHECKPOINT, FILE_TEXT_ENCODER, FILE_VAE
from pixlstash.utils.comfyui_utilities import ZEROED_CONDITIONING_CLASSES

# Stamped beside every cached value, so a change of rule re-keys visibly.
# Stack overrides are keyed on workflow keys, not on core hashes, so a
# CORE_VERSION bump regroups automatic stacks without losing a user's choice.
WORKFLOW_KEY_VERSION = "v1"
# v2: the v1 strip, then the second pass of :func:`_core_v2` (dead nodes,
# string primitives, film grain, seed variance, loader variants).
# v3: v2 also strips integer primitives, previews, prompt builders, the project
# loader and model patches, and reads samplers and savers as the stock ones.
# v4: a third pass (:func:`_core_v4`) takes out filing wires, seed nodes, every
# model patch, likeness gates and intermediate saves, and reads the PixlStash
# picture loader and a checkpoint loader used only for its model as stock ones.
# v5: the negative side is off the core (:func:`_core_v5`): a typed negative
# prompt and a zeroed one are one workflow.
CORE_VERSION = "v5"
# The same rule as a number: what the core passes compare against, so a retired
# rule can still be derived for a data step's label maps.
_LIVE_RULE = 5

ASSET_REFERENCE_PREFIX = "asset:"

# What an address on the core graph is spelled with, so a core address and a
# base slot label (a bare digest) can never be read as each other.
CORE_ADDRESS_PREFIX = "core:"

STRUCTURAL = "structural"
RECIPE = "recipe"

# The filename guess for a LoRA slot's mark. Speed LoRAs change how a workflow
# samples (steps, CFG), so they are part of the workflow; anything else is
# taken to be the look. The guess is frozen on first sight, so precision beats
# recall: a false "structural" pulls a character LoRA into the card key. Hence
# whole words only ("superturbo_style" stays recipe), "hyper" only as Hyper-SD,
# and a step count of at most two digits (speed LoRAs run 1-16 steps; a
# training checkpoint says "3000steps").
_STRUCTURAL_LORA_RE = re.compile(
    r"(?<![a-z])(lightning|turbo|lcm|lightx2v|causvid|dmd2?|tcd|pcm)(?![a-z])"
    r"|(?<![a-z])hyper[-_ ]?(sd|sdxl|flux)(?![a-z])"
    r"|(?<![a-z])sdxl[-_ ]?flash(?![a-z])"
    r"|(?<![a-z0-9])\d{1,2}[-_ ]?steps?(?![a-z])"
)

# A widget naming the picture a run starts from. It is an asset in the
# structural hash, but an input rather than part of the workflow, so it never
# reaches the card key: an img2img workflow is one card whatever it was fed.
# By name, because the stored document holds only a reference and cannot say
# whether it was a picture or a model. A custom node naming its input
# picture some other way still splits cards per picture.
_PICTURE_WIDGET_RE = re.compile(r"(^|_)(image|images|video|mask)(_|$)")
# Every widget a base model is named by, so "other checkpoint" says which model
# changed rather than falling back to "other models". The shelf loader names
# its checkpoint by id, not by filename (#1416).
#
# **The one answer to "is this the base model".** The retired workflow shelf
# kept a `BASE_WIDGETS` of its own and it drifted from this set (#1416), and
# `workflow_card_service._SLOT_KINDS` later drifted the same way. Which KIND of
# base model a spelling is lives beside it in :func:`base_model_kind`, and the
# card service asks that rather than keeping a copy (#1622).
CHECKPOINT_WIDGETS = frozenset(
    {
        "ckpt_name",
        "unet_name",
        "diffusion_model",
        "model_path",
        "checkpoint_id",
    }
)


# The base-model spellings that are a diffusion model on its own (a UNET) rather
# than a whole checkpoint. A graph carrying both is led by its checkpoint.
_UNET_WIDGETS = frozenset({"unet_name", "diffusion_model"})


def base_model_kind(widget: str) -> Optional[str]:
    """``checkpoint`` or ``unet`` for a widget naming the base model, else ``None``.

    Derived from :data:`CHECKPOINT_WIDGETS`, so a widget added there is a base
    model everywhere the same day.
    """
    if widget not in CHECKPOINT_WIDGETS:
        return None
    return "unet" if widget in _UNET_WIDGETS else "checkpoint"


def model_fix_kind(class_type: str, widget: str) -> Optional[str]:
    """The shelf ``file_kind`` a model fix may put in this loader field, or ``None``.

    A fix replaces a missing file with a shelf model of the kind the slot
    takes (``PUT /workflows/{key}/model-fix``), and every read of a fix -
    which slots it names, which fields a run rewrites, which covers it
    supersedes - asks this, so a file of the same name in another kind of
    slot is never touched. ``clip_name`` on a vision loader is an image
    encoder, not a text encoder (the clone dialog's rule, and the pre-flight's
    ``clip_vision`` folder).
    """
    if widget in CHECKPOINT_WIDGETS:
        return FILE_CHECKPOINT
    if widget == "vae_name":
        return FILE_VAE
    if widget.startswith("clip_name") and "CLIPVision" not in class_type:
        return FILE_TEXT_ENCODER
    return None


PLUMBING = "plumbing"
UPSCALE = "upscale"
FACE_DETAILER = "face_detailer"
SEED_VARIANCE = "seed_variance"
# A save of what the graph goes on to sample again (the first pass's picture).
# Read off the wiring by :func:`intermediate_saves`, not by class, so
# :func:`node_groups` never answers it.
INTERMEDIATE_SAVE = "intermediate_save"
POST_PROCESS = "post_process"
LORA = "lora"

# Only these reach a stored document: API graphs have no Reroute or Note, and
# the UI reduction drops them before anything is stored.
_PLUMBING_CLASSES = frozenset({"PreviewImage"})
# The pack's upscale loader is the stock one's stand-in (`_CANONICAL_LOADERS`),
# so it goes with the stage too.
_UPSCALE_CLASS_RE = re.compile(
    r"^(UpscaleModelLoader|PixlStashUpscaleModelLoader|ImageUpscaleWithModel"
    r"|ImageScale|LatentUpscale|UltimateSDUpscale)"
)
_LATENT_UPSCALE_RE = re.compile(r"^LatentUpscale")
# SeedVR2 is an upscaler (#1939), and every node of it says so: ComfyUI's own
# (`SeedVR2Conditioning` and friends) and the SeedVR2 pack's
# (`SeedVR2VideoUpscaler`, its `SeedVR2Load*Model` loaders). Read for the
# card's type and stages only, never by `node_groups`: stripping it from the
# core would move every SeedVR2 workflow's identity, which is a core rule.
SEEDVR2_CLASS_RE = re.compile(r"^SeedVR2")
_FACE_DETAILER_CLASS_RE = re.compile(
    r"^(FaceDetailer|Detailer|SAMLoader|SAMDetector|UltralyticsDetectorProvider"
    r"|BboxDetector|SegmDetector|ONNXDetector)"
)
_SAMPLER_CLASS_RE = re.compile(r"Sampler")
# A node that writes frames out as a video or an animation: ComfyUI's
# SaveVideo / SaveWEBM / SaveAnimatedWEBP|PNG, and VideoHelperSuite's combine.
# The OUTPUT decides, not the latent: Wan 2.2 text to image starts from
# `EmptyHunyuanLatentVideo` and saves one picture, and is text to image.
_VIDEO_OUTPUT_RE = re.compile(r"^Save(Video|WEBM|Animated)|VideoCombine")
# Noise on the conditioning before sampling: a variation knob, not a different
# workflow, so it is a stage (on or off in the default recipe), not core.
_SEED_VARIANCE_CLASSES = frozenset({"SeedVarianceEnhancer"})

# Core rule v2's second pass (:func:`_core_v2`), which only the core strip
# applies. A text box feeding a prompt is where the prompt was typed, not a
# step; a filter of one picture in, one picture out after the decode is a look.
_STRING_PRIMITIVE_CLASSES = frozenset(
    {"Textbox", "Text Multiline", "JWString", "\u270f\ufe0f Literal String"}
)
# Core rule v3's additions to that plumbing: integer primitives (`PrimitiveInt`
# is plumbing by its prefix already, `node_groups`), a preview, a
# prompt builder, the project a saver files into, and model patches (one MODEL
# in, MODEL out, stepped through by `_through_input`'s single-input fallback,
# as a LoRA loader is). # ponytail: a class list, because the stored document
# has no output types to read "MODEL in, MODEL out" from; a rule once it does.
_V3_PLUMBING_CLASSES = frozenset(
    {
        "Seed",
        "JWInteger",
        "PreviewAny",
        "LoRACharacterPromptBuilder",
        "PixlStashProjectLoader",
        "ModelSamplingAuraFlow",
        "PathchSageAttentionKJ",
    }
)
# The same sampler and the same save, other spellings (core rule v3).
#
# `PixlStashVideoSaver` is `SaveVideo`'s twin and is not here (#1912): adding
# it regroups every graph that holds the node, which is a new core rule and
# its data step, and nothing is misfiled without it. A video queued from a
# canvas PixlStash opened is filed by the workflow's tag, not by its core.
# It goes in with the next rule that is cut for a reason of its own.
_V3_CANONICAL_CLASSES = {
    "KSamplerAdvanced": "KSampler",
    "PixlStashPictureSaver": "SaveImage",
}
_POST_PROCESS_CLASSES = frozenset(
    {"PhotoFilmGrain", "Image Levels Adjustment", "ImageSharpen", "ImageBlur"}
)
# Core rule v4's additions (:func:`_core_v4`). Seed nodes v3's list missed, and
# the picture loader that reads the library where `LoadImage` reads a file.
_V4_PLUMBING_CLASSES = frozenset({"SeedGenerator", "Seed (rgthree)"})
_V4_CANONICAL_CLASSES = {"PixlStashPictureLoader": "LoadImage"}
# The project, set and character a picture is filed into, wired from loader to
# loader to saver: where a result lands, never what the graph does.
_FILING_INPUT_PREFIX = "pixlstash_"
# What a node with no consumer may still be for: it writes, shows or sends.
# Anchored on purpose: a bare `Combine` or `Output` also matched
# `ConditioningCombine` and friends, so orphan conditioning was never pruned.
# `Output$` keeps a node NAMED as an output (`ImageOutput`); `Save` covers
# every `*Saver`.
_SINK_CLASS_RE = re.compile(
    r"Save|Preview|VideoCombine|Export|Upload|WebSocket|^Send|Send(Image|Video|To)"
    r"|Output$",
    re.IGNORECASE,
)
# A loader's GGUF / multi-GPU spelling loads the same thing as the stock one.
_LOADER_VARIANT_RE = re.compile(r"GGUF(?:Advanced)?|DisTorch2?|MultiGPU")
_CANONICAL_LOADERS = {
    "UnetLoader": "UNETLoader",
    "CheckpointLoaderAdvanced": "CheckpointLoaderSimple",
    "PixlStashCheckpointLoader": "CheckpointLoaderSimple",
    "PixlStashCLIPLoader": "CLIPLoader",
    "PixlStashVAELoader": "VAELoader",
    "PixlStashControlNetLoader": "ControlNetLoader",
    "PixlStashUpscaleModelLoader": "UpscaleModelLoader",
}

# What a removed node's output stands for when an edge is re-wired through it:
# the input carrying the same stream. A LoRA loader passes MODEL on slot 0 and
# CLIP on slot 1; everything else stripped here passes one picture or latent.
_LORA_THROUGH = ("model", "clip")
_STREAM_INPUTS = ("image", "images", "pixels", "samples", "latent_image", "latent")
_MAX_THROUGH_HOPS = 256


@dataclass(frozen=True)
class Slot:
    """One model a workflow names, addressed so it survives re-serialisation.

    ``label`` is the loader node's Weisfeiler-Leman label at topology tier plus
    the widget name, so it is the same however the file numbered its nodes.
    Refined until stable, so loaders in a long chain are told apart; only
    loaders WL cannot separate (genuine twins) share a label and a mark.

    **A label only means something within one topology.** At full refinement
    it encodes the whole graph, so adding a PreviewImage changes every label.
    Marks and parameter addresses keyed by label must be keyed with the
    topology too, as :func:`workflow_key` is.
    """

    label: str
    node_id: str
    class_type: str
    widget: str
    asset: str
    is_lora: bool


def is_lora_widget(widget: str) -> bool:
    """Whether this widget names a LoRA, so its slot takes a mark.

    Both spellings carry the numbered form a stacker gives its second and third
    slot (`lora_name_2`, `lora_sha256_2`), and the filename one also the row of
    a ComfyUI stack loader (`loras.0.lora_name`). A slot missed here is not a LoRA
    slot, so it reaches the card key unconditionally and a character LoRA swap
    forks the workflow into a new card.
    """
    return bool(
        LORA_FILENAME_FIELD_RE.match(widget) or LORA_DIGEST_FIELD_RE.match(widget)
    )


def lora_assets(document: dict) -> set[str]:
    """Every LoRA file a stored document loads, as its ``asset:`` reference.

    A read of the document as stored, with no reduction: which files, not
    which slot each sat in, which is all a picture filter asks. A widget that
    :func:`is_lora_widget` names and whose value is a reference counts;
    anything else in a LoRA widget (a nulled or unfilled one) names no file.
    """
    found = set()
    for node in document.values():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if not isinstance(inputs, dict):
            continue
        for widget, value in inputs.items():
            if (
                is_lora_widget(str(widget))
                and isinstance(value, str)
                and value.startswith(ASSET_REFERENCE_PREFIX)
            ):
                found.add(value)
    return found


def slots(document: dict) -> list[Slot]:
    """Every model slot a stored document names, pictures excluded.

    Args:
        document: A stored structural document, assets as references.

    Raises:
        WorkflowGraphError: The document holds no usable node, or is a raw
            graph rather than a stored document.
    """
    return _slots(_reduce(document))


def live_slots(document: dict) -> list[Slot]:
    """:func:`slots` without the ones on dead nodes, which a run never loads.

    A loader wired into nothing (a left-over second UNET and its LoRA) never
    runs, as ComfyUI executes backwards from its outputs; the LoRA chain
    already ignores it (``comfyui_recipe_service._live_graph``), so a default
    recipe counting it shows a LoRA Edit LoRAs can neither see nor remove.
    Dead is :func:`_prune`'s rule, offline; the labels are :func:`slots`'.

    Raises:
        WorkflowGraphError: As :func:`slots`.
    """
    nodes = _reduce(document)
    live, _pruned, _refused = _prune(nodes)
    return [slot for slot in _slots(nodes) if slot.node_id in live]


def _slots(nodes: dict[str, ReducedNode]) -> list[Slot]:
    """:func:`slots` over an already-reduced document.

    Split out so :func:`live_slots` can prune the nodes it has already reduced
    rather than reduce the document twice.
    """
    labels = node_labels(drop_widgets(nodes), rounds=None)
    found = []
    for node_id, node in nodes.items():
        for widget, value in node.widgets:
            if value is None:
                continue
            if _PICTURE_WIDGET_RE.search(widget) or widget in INPUT_IMAGE_FIELDS.get(
                node.class_type, ()
            ):
                continue
            found.append(
                Slot(
                    label=f"{labels[node_id]}/{widget}",
                    node_id=node_id,
                    class_type=node.class_type,
                    widget=widget,
                    asset=value,
                    is_lora=is_lora_widget(widget),
                )
            )
    return sorted(found, key=lambda s: (s.label, s.asset))


def _reduce(document: dict) -> dict[str, ReducedNode]:
    """The document's reduction, each widget carrying its asset reference.

    ``reduce_api_graph`` nulls a reference under a filename widget (it has no
    extension), which would make two loaders with swapped models look alike, so
    the references are put back from the document.

    Raises:
        WorkflowGraphError: A widget holds a readable asset, meaning this is a
            raw graph. Every function here would otherwise see no models and
            quietly collapse every checkpoint into one card.
    """
    nodes = reduce_api_graph(document)
    raw = {str(node_id): node for node_id, node in document.items()}
    reduced = {}
    for node_id, node in nodes.items():
        if any(
            value is not None and not value.startswith(ASSET_REFERENCE_PREFIX)
            for _, value in node.widgets
        ):
            raise WorkflowGraphError(
                f"node {node_id} names an asset by value; workflow identity "
                "needs a stored document (structural_document), not a raw graph"
            )
        inputs = raw[node_id].get("inputs") or {}
        widgets = tuple(
            (name, _reference(inputs.get(name))) for name, _ in node.widgets
        )
        reduced[node_id] = ReducedNode(node.class_type, widgets, node.inputs)
    return reduced


def _reference(value: object) -> Optional[str]:
    if isinstance(value, str) and value.startswith(ASSET_REFERENCE_PREFIX):
        return value
    return None


def topology_node_labels(document: dict) -> dict[str, str]:
    """Each node's slot label within its topology: ``{node_id: label}``.

    The same label :class:`Slot` carries, without the ``/widget`` suffix, so it
    addresses a whole node rather than one of its model widgets. That is the
    address ``workflow_default_override`` uses - a node id is whatever the file
    that was serialised last happened to call it, and the same workflow rebuilt
    from scratch renumbers every one of them.

    Refined until stable (``rounds=None``), exactly as :func:`slots` refines,
    so the two agree about which node a label names.

    Raises:
        WorkflowGraphError: The document holds no usable node, or is a raw
            graph rather than a stored document.
    """
    return node_labels(drop_widgets(_reduce(document)), rounds=None)


def guess_mark(normalized_filename: str) -> str:
    """The first-sight guess for a LoRA slot: ``structural`` or ``recipe``.

    **Frozen by the caller, never recomputed.** Re-guessing as pictures arrive
    would silently re-key cards; the guess is only where the mark starts.
    """
    if _STRUCTURAL_LORA_RE.search(normalized_filename.lower()):
        return STRUCTURAL
    return RECIPE


def workflow_key(
    topology_hash: str,
    workflow_slots: list[Slot],
    structural_labels: Collection[str],
    promoted: Collection[tuple[str, str]] = (),
) -> str:
    """The card key: topology, non-LoRA models and structural LoRA slots.

    Args:
        topology_hash: The document's topology hash.
        workflow_slots: :func:`slots` of the document.
        structural_labels: Labels of the LoRA slots marked structural. A LoRA
            slot not named here is a recipe slot and does not reach the key.
        promoted: ``(label, asset)`` of the LoRA files promoted one at a time
            (``workflow_lora_promotion``). A recipe slot holding exactly that
            file reaches the key; the same slot holding any other file does
            not. Empty by default, so a topology with no promotion keys the
            way it always has.
    """
    pairs = sorted(
        [slot.label, slot.asset]
        for slot in workflow_slots
        if not slot.is_lora
        or slot.label in structural_labels
        or (slot.label, slot.asset) in promoted
    )
    return _digest([WORKFLOW_KEY_VERSION, topology_hash, pairs])


@dataclass(frozen=True)
class LoaderSwap:
    """A PixlStash loader a model fix put in place of the workflow's own (#1605).

    Swapping the node changes the topology, so a picture made with the swapped
    graph would file on a card of its own. This is what reads it back as the
    original: :func:`unswapped` puts the original loader back in a stored
    document before the card key is computed. Keyed by the swapped topology
    and the node's label in it, as a slot is.

    ``fields`` is ``(swapped widget, the reference it holds, original widget,
    the reference to read it as)`` per file, the original reference naming the
    file the node loads (a model fix's replacement then reads as its original
    through ``workflow_cards.fixed_slots``, as a rewritten name does).
    """

    topology_hash: str
    node_label: str
    class_type: str
    swap_class: str
    fields: tuple[tuple[str, str, str, str], ...]


def loader_swaps(
    original: dict, swapped: dict, files: dict[str, dict[str, tuple[str, str]]]
) -> tuple[str, list[LoaderSwap]]:
    """The swapped topology and a :class:`LoaderSwap` per swapped node.

    Args:
        original: The API graph before the swap.
        swapped: The same graph, node ids kept, with loaders swapped.
        files: ``{node_id: {swapped widget: (original widget, filename)}}``
            for each swapped node; the swapped widget holds the file's digest.

    Raises:
        WorkflowGraphError: Either graph will not reduce.
    """
    before = reduce_api_graph(original)
    after = reduce_api_graph(swapped)
    topology = graph_key(drop_widgets(before))
    labels = node_labels(drop_widgets(after), rounds=None)
    swaps = [
        LoaderSwap(
            topology_hash=topology,
            node_label=labels[node_id],
            class_type=before[node_id].class_type,
            swap_class=after[node_id].class_type,
            fields=tuple(
                sorted(
                    (
                        widget,
                        asset_reference(
                            str(swapped[node_id]["inputs"][widget]).lower()
                        ),
                        original_widget,
                        asset_reference(normalized_filename(filename)),
                    )
                    for widget, (original_widget, filename) in by_widget.items()
                )
            ),
        )
        for node_id, by_widget in files.items()
    ]
    return graph_key(drop_widgets(after)), swaps


def unswapped(
    document: dict, swaps: Collection[LoaderSwap]
) -> tuple[Optional[str], dict]:
    """*document* with each swapped-in loader put back, and the topology it is then.

    ``(None, document)`` when no node of *document* is one of *swaps*: a node
    matches on its label, its class and exactly the references the swap
    recorded, so a PixlStash loader holding another file, or a second one,
    stays what it is. The document put back must then BE the recorded
    topology, so a graph where only some of a run's swapped loaders match
    keys as itself. One placed by hand with the very files a swap recorded is
    the same graph, and so the same variant: it cards as the original too.
    *swaps* are those of the document's own topology.

    Raises:
        WorkflowGraphError: The document will not reduce.
    """
    if not swaps:
        return None, document
    by_label: dict[str, list[LoaderSwap]] = {}
    for swap in swaps:
        by_label.setdefault(swap.node_label, []).append(swap)
    restored = dict(document)
    topologies = set()
    for node_id, label in topology_node_labels(document).items():
        node = document[node_id]
        inputs = node.get("inputs") or {}
        held = {
            name: value
            for name, value in inputs.items()
            if isinstance(value, str) and value.startswith(ASSET_REFERENCE_PREFIX)
        }
        matching = [
            s
            for s in by_label.get(label, ())
            if s.swap_class == node.get("class_type")
            and held == {w: ref for w, ref, _, _ in s.fields}
        ]
        if not matching:
            continue
        # Two originals swapped to this one graph (a core and a GGUF loader
        # holding the same file) leave which it was a guess.
        topologies.update(s.topology_hash for s in matching)
        swap = matching[0]
        # Links only: the original's other widgets are parameters, nulled in a
        # stored document, and widget names never reach the topology.
        put_back = {name: value for name, value in inputs.items() if is_link(value)}
        put_back.update({widget: ref for _, _, widget, ref in swap.fields})
        restored[node_id] = {"class_type": swap.class_type, "inputs": put_back}
    if len(topologies) != 1:
        # None matched, or two swaps disagree about the graph this was (or
        # which loader a node was): a guess, so the document keys as itself.
        return None, document
    topology = topologies.pop()
    if graph_key(drop_widgets(reduce_api_graph(restored))) != topology:
        # Only some of a run's swapped loaders matched (another holds other
        # files), so what was put back is not the graph they were swapped
        # from, and keying it there would cache the wrong slots on it.
        return None, document
    return topology, restored


# The post-processing groups a card says it has, in the order a name lists
# them. A tuple and not the set itself: the cached value is a string, and two
# derivations of one topology have to compare equal byte for byte.
SPECIAL_GROUPS = (UPSCALE, FACE_DETAILER, SEED_VARIANCE, INTERMEDIATE_SAVE)

# A class that only LOADS the thing, and so is not on its own evidence the
# graph does it. `node_groups` groups these with the work they feed because it
# exists to STRIP a group whole - leaving a detector loader behind while
# removing its detailer would change the stack key for nothing. Printing is the
# opposite case: a `SAMLoader` sitting in a document with no detailer in front
# of it must not put "+ FaceDetailer" on the card's only identifying text.
_LOADER_CLASS_RE = re.compile(r"(Loader|DetectorProvider)$")


def special_groups(document: dict) -> tuple[str, ...]:
    """Which of :data:`SPECIAL_GROUPS` this document actually DOES.

    The stages :func:`stage_groups` reads, asked of one graph on its own: what
    a card *has* is what its name is allowed to say.

    **Narrower than the strip, deliberately.** Over-inclusion is free when the
    answer is which nodes to remove and costly when it is a sentence printed on
    the card, so a group counts only where some node in it does the work rather
    than loads the model for it (:data:`_LOADER_CLASS_RE`).

    Raises:
        WorkflowGraphError: The document is a raw graph rather than a stored one.
    """
    nodes = _reduce(document)
    present = {
        group
        for node_id, group in stage_groups(nodes).items()
        if group in SPECIAL_GROUPS
        and not _LOADER_CLASS_RE.search(nodes[node_id].class_type)
    }
    if intermediate_saves(nodes):
        present.add(INTERMEDIATE_SAVE)
    # A graph that runs SeedVR2 upscales, beside whatever else it samples.
    if seedvr2_upscalers(nodes):
        present.add(UPSCALE)
    return tuple(group for group in SPECIAL_GROUPS if group in present)


# How a graph upscales, in the order a description lists them.
UPSCALE_ULTIMATE_SD = "ultimate_sd"
UPSCALE_MODEL = "model"
UPSCALE_LATENT = "latent"
UPSCALE_RESIZE = "resize"


def upscale_kinds(document: dict) -> tuple[str, ...]:
    """How this stored document's upscale stage upscales; empty when it has none.

    The stage is one checkbox whatever it does, and a tiled diffusion upscale
    is not a resize: this is what the owner is switching on or off. A plain
    resize is named only when nothing else upscales, since a 4x model is
    commonly scaled back down by one.

    Raises:
        WorkflowGraphError: The document is a raw graph rather than a stored one.
    """
    nodes = _reduce(document)
    classes = {
        nodes[node_id].class_type
        for node_id, group in stage_groups(nodes).items()
        if group == UPSCALE
    }
    kinds = [
        kind
        for kind, prefix in (
            (UPSCALE_ULTIMATE_SD, "UltimateSDUpscale"),
            (UPSCALE_MODEL, "ImageUpscaleWithModel"),
            (UPSCALE_LATENT, "LatentUpscale"),
        )
        if any(cls.startswith(prefix) for cls in classes)
    ]
    if not kinds and any(cls.startswith("ImageScale") for cls in classes):
        kinds.append(UPSCALE_RESIZE)
    return tuple(kinds)


# What a graph's core DOES that a generated name cannot otherwise say (#1722):
# two cards with one model, one type and one post-processing can still be
# genuinely different workflows. In the order a name lists them; reference
# counts are spelled ``references:N``.
TWO_PASS = "two_pass"
REFINE = "refine"
MODEL_PER_PASS = "model_per_pass"
LIKENESS_GATE = "likeness_gate"
NEGATIVE_PROMPT = "negative_prompt"
REFERENCES_PREFIX = "references:"
TRAITS = (
    TWO_PASS,
    REFINE,
    MODEL_PER_PASS,
    LIKENESS_GATE,
    NEGATIVE_PROMPT,
)
_LIKENESS_GATE_CLASSES = frozenset(
    {"PixlStashFaceLikenessGate", "PixlStashPictureLikenessGate"}
)
_TEXT_ENCODER_CLASS_RE = re.compile(r"TextEncode")


def graph_traits(document: dict, *, strip_loras: bool = True) -> tuple[str, ...]:
    """What this stored document's core does beyond its type and its stages.

    *strip_loras* is :func:`core_hash`'s, and a caller passes the value its
    grouping uses, so the traits are read off the core that grouped them.

    Raises:
        WorkflowGraphError: The document is a raw graph, or nothing survives
            the core strip.
    """
    return reduced_traits(_reduce(document), strip_loras=strip_loras)


def reduced_traits(
    nodes: dict[str, ReducedNode], *, strip_loras: bool = True
) -> tuple[str, ...]:
    """:func:`graph_traits` of an already reduced graph, raw or stored.

    **Read off the core graph, never the whole one**: the same strip as
    :func:`core_hash`, so two graphs one automatic workflow groups always have
    the same traits, and a trait can only name a difference the grouping kept.
    A hires fix's second sampler is an upscale stage there and is gone, so it
    is not "two-pass"; a refine through an upscale model reads as a decode fed
    straight back into a sampler, which is what it is.

    Class types and edges only, so a manual workflow's raw graph answers as
    its stored document would.
    """
    core = _core_of(nodes, strip_loras)[0]
    samplers = {
        node_id
        for node_id, node in core.items()
        if _SAMPLER_CLASS_RE.search(node.class_type)
        and any(name == "latent_image" for name, _, _ in node.inputs)
    }
    present: set[str] = set()
    for node_id in samplers:
        found = _upstream_sampler(core, node_id, samplers)
        if found is None:
            continue
        source, encoded = found
        present.add(REFINE if encoded else TWO_PASS)
        if _model_root(core, source) != _model_root(core, node_id):
            present.add(MODEL_PER_PASS)
    if any(n.class_type in _LIKENESS_GATE_CLASSES for n in core.values()):
        present.add(LIKENESS_GATE)
    # Off the core since rule v5, so read off the v4 graph: the one trait that
    # can differ inside a workflow. It is never in a name; it says which of a
    # workflow's graphs has a negative prompt to type, and that one is the base.
    with_negative = _core_of(nodes, strip_loras, rule=4)[0]
    if any(_negative_is_prompted(with_negative, n) for n in with_negative.values()):
        present.add(NEGATIVE_PROMPT)
    traits = [trait for trait in TRAITS if trait in present]
    # Pictures, not ReferenceLatent nodes: a Flux 2 edit feeds each picture
    # through two of them (positive and negative), so counting nodes said "4
    # References" of one picture and one reference. The picture being edited
    # is a reference there too, and "Image to Image" already names it, so the
    # count is the pictures beside it. A graph with no loader has only its
    # distinct reference latents to count.
    referencing = [n for n in core.values() if n.class_type == "ReferenceLatent"]
    loaders = sum(is_picture_loader(n.class_type) for n in core.values())
    references = (
        loaders - 1
        if referencing and loaders
        else len(
            {
                next(
                    (
                        (source, slot)
                        for name, source, slot in n.inputs
                        if name == "latent"
                    ),
                    id(n),
                )
                for n in referencing
            }
        )
    )
    if references:
        traits.append(f"{REFERENCES_PREFIX}{references}")
    return tuple(traits)


def _upstream_sampler(
    nodes: dict[str, ReducedNode], node_id: str, samplers: set[str]
) -> Optional[tuple[str, bool]]:
    """The sampler whose picture or latent *node_id* is fed, and whether the
    picture left latent space between them (a VAE encode or decode lies on the
    way). ``None`` when none does.

    Walks the picture/latent stream only (:data:`_STREAM_INPUTS`, and any
    ``*_image`` input, which is how a crop-and-stitch pass names its picture:
    ``inpaint_image``), so a model or a conditioning shared with another
    sampler is not mistaken for a pass. A decode counts as well as an encode:
    a node that encodes inside itself (``InpaintEasyModel``) has no
    ``VAEEncode`` to find, but the decode it was fed is on the way.
    """

    def streams(name: str) -> bool:
        return name in _STREAM_INPUTS or name.endswith("_image")

    stack = [
        (source, False) for name, source, _ in nodes[node_id].inputs if streams(name)
    ]
    seen: set[str] = set()
    while stack:
        current, encoded = stack.pop()
        if current in seen or current not in nodes:
            continue
        seen.add(current)
        if current in samplers:
            return current, encoded
        node = nodes[current]
        encoded = encoded or node.class_type.startswith(("VAEEncode", "VAEDecode"))
        stack.extend(
            (source, encoded) for name, source, _ in node.inputs if streams(name)
        )
    return None


def _model_root(nodes: dict[str, ReducedNode], node_id: str) -> Optional[str]:
    """The node a sampler's model chain starts at: its loader.

    Through a ``basic_pipe`` too (Impact Pack bundles the model in one), or
    two passes sharing a model by pipe would read as a model each.
    """
    seen: set[str] = set()
    current: Optional[str] = node_id
    while current in nodes and current not in seen:
        seen.add(current)
        edge = next(
            (
                source
                for wanted in ("model", "guider", "basic_pipe")
                for name, source, _ in nodes[current].inputs
                if name == wanted
            ),
            None,
        )
        if edge is None:
            return current
        current = edge
    return current


def _negative_is_prompted(nodes: dict[str, ReducedNode], node: ReducedNode) -> bool:
    """Whether *node*'s ``negative`` input is a typed prompt.

    The walk follows conditioning only and stops at ``ConditioningZeroOut``,
    whose input is the positive prompt: zeroing that is "no negative".
    """
    stack = [source for name, source, _ in node.inputs if name == "negative"]
    seen: set[str] = set()
    while stack:
        current = stack.pop()
        if current in seen or current not in nodes:
            continue
        seen.add(current)
        upstream = nodes[current]
        if upstream.class_type in ZEROED_CONDITIONING_CLASSES:
            continue
        if _TEXT_ENCODER_CLASS_RE.search(upstream.class_type):
            return True
        stack.extend(
            source
            for name, source, _ in upstream.inputs
            if name.startswith("conditioning")
        )
    return False


def node_groups(nodes: dict[str, ReducedNode]) -> dict[str, Optional[str]]:
    """Each node's taxonomy group, or ``None`` for one that does real work.

    A sampler is post-processing only when its latent comes straight from a
    latent upscale: that pair is a hires fix, and the second sampler goes with
    the upscale it refines.
    """
    groups: dict[str, Optional[str]] = {}
    for node_id, node in nodes.items():
        cls = node.class_type
        if cls in _PLUMBING_CLASSES or cls.startswith("Primitive"):
            groups[node_id] = PLUMBING
        elif _UPSCALE_CLASS_RE.match(cls):
            groups[node_id] = UPSCALE
        elif _FACE_DETAILER_CLASS_RE.match(cls):
            groups[node_id] = FACE_DETAILER
        elif cls in _SEED_VARIANCE_CLASSES:
            groups[node_id] = SEED_VARIANCE
        elif any(is_lora_widget(name) for name, _ in node.widgets) or (
            "lora" in cls.lower() and "loader" in cls.lower()
        ):
            groups[node_id] = LORA
        elif _SAMPLER_CLASS_RE.search(cls) and any(
            name == "latent_image"
            and source in nodes
            and _LATENT_UPSCALE_RE.match(nodes[source].class_type)
            for name, source, _ in node.inputs
        ):
            groups[node_id] = UPSCALE
        else:
            groups[node_id] = None
    return groups


def stage_groups(nodes: dict[str, ReducedNode]) -> dict[str, Optional[str]]:
    """:func:`node_groups` as a stage reads it: what a card offers to switch
    off, and what switching it off takes out.

    Narrower for :data:`UPSCALE`, whose classes also size pictures that are
    not the result. A node of the group that samples or feeds a sampler, with
    no sampler upstream, prepares an input (img2img's resize to the model's
    size). An ``ImageScale*`` whose width or height is read off a picture,
    with no sampler after it, fits the result to that picture for a paste or
    a batch. Neither enlarges the result, so neither is the stage. An upscale
    with no sampler on either side (a branch upscaling a loaded picture) and
    a resize to a picture's size that is sampled again (a hires fix) are. A
    loader has nothing upstream to place it by and keeps its class's group. A
    latent upscale sized off a picture is still a hires fix: its second
    sampler is in the group by its latent.

    The core strip keeps :func:`node_groups`: also dropping these there costs
    nothing, and narrowing it would move every such graph's identity.
    """
    groups = node_groups(nodes)
    # What a node reads as its `sampler` names the algorithm (KSamplerSelect)
    # and samples nothing itself.
    algorithms = {
        source
        for node in nodes.values()
        for name, source, _ in node.inputs
        if name == "sampler"
    }
    samplers = {
        node_id
        for node_id, node in nodes.items()
        if _SAMPLER_CLASS_RE.search(node.class_type) and node_id not in algorithms
    }

    upstream = {
        node_id: [source for _, source, _ in node.inputs]
        for node_id, node in nodes.items()
    }
    downstream: dict[str, list[str]] = {node_id: [] for node_id in nodes}
    for node_id, sources in upstream.items():
        for source in sources:
            if source in downstream:
                downstream[source].append(node_id)

    # ComfyUI runs only what an output reads, so a sampler none reads is no
    # pass for a node whose picture is saved.
    live: set[str] = set()
    pending = [i for i, node in nodes.items() if _SINK_CLASS_RE.search(node.class_type)]
    while pending:
        node_id = pending.pop()
        if node_id in nodes and node_id not in live:
            live.add(node_id)
            pending.extend(upstream[node_id])

    def meets_a_sampler(node_id: str, edges: dict[str, list[str]]) -> bool:
        seen: set[str] = set()
        stack = list(edges[node_id])
        while stack:
            current = stack.pop()
            if current in seen or current not in nodes:
                continue
            if current in samplers and (current in live or node_id not in live):
                return True
            seen.add(current)
            stack.extend(edges[current])
        return False

    def sized_off_a_picture(node: ReducedNode) -> bool:
        return node.class_type.startswith("ImageScale") and any(
            name in ("width", "height")
            and source in nodes
            and any(n in ("image", "images") for n, _, _ in nodes[source].inputs)
            for name, source, _ in node.inputs
        )

    for node_id, group in groups.items():
        if group != UPSCALE:
            continue
        node = nodes[node_id]
        # A sampler joins the group through a latent upscale; with no sampler
        # before it, it is the graph's first pass, not a hires fix.
        sampled = node_id in samplers or meets_a_sampler(node_id, downstream)
        if (sampled and node.inputs and not meets_a_sampler(node_id, upstream)) or (
            not sampled and sized_off_a_picture(node)
        ):
            groups[node_id] = None
    return groups


def _through_input(node: ReducedNode, group: str, slot: int) -> Optional[str]:
    names = {name for name, _, _ in node.inputs}
    if group == LORA:
        wanted = _LORA_THROUGH[slot] if slot < len(_LORA_THROUGH) else None
        return wanted if wanted in names else None
    for name in _STREAM_INPUTS:
        if name in names:
            return name
    return next(iter(names)) if len(names) == 1 else None


def core_hash(document: dict, *, strip_loras: bool = True) -> str:
    """The automatic stack key: the topology without plumbing or post-processing.

    Removed nodes are stepped through rather than cut out, so a sampler fed by
    a LoRA loader reads as fed by the checkpoint, and a save node fed by an
    upscale reads as fed by the decode. Checkpoint names never reach the
    topology tier, so members differing only in checkpoint stack.

    Args:
        document: A stored structural document.
        strip_loras: Remove LoRA loaders too, so an extra character LoRA
            loader does not split a stack.

    Raises:
        WorkflowGraphError: Nothing is left once the strip groups are removed.
    """
    return graph_key(_core_graph(document, strip_loras))


def core_node_labels(document: dict, *, strip_loras: bool = True) -> dict[str, str]:
    """Each surviving node's label on the core graph: ``{node_id: label}``.

    The **core address** (#1622). A slot label is refined over the whole
    topology, so it means nothing outside one topology, and a workflow spans
    several. Every topology of one automatic workflow shares a
    :func:`core_hash`, so their stripped graphs are isomorphic and these
    labels agree across all of them: the sampler of the graph with a detailer
    and the sampler of the one without get the same label.

    The same strip as :func:`core_hash`, so the hash and the address cannot
    disagree about what the core is. Nodes the strip removes (plumbing, stages,
    LoRA loaders, dead nodes) have no core label and are left out.

    Raises:
        WorkflowGraphError: The document is a raw graph, or nothing survives.
    """
    return node_labels(_core_graph(document, strip_loras), rounds=None)


def core_node_ids(document: dict, *, strip_loras: bool = True) -> set[str]:
    """The node ids :func:`core_node_labels` labels, without the refinement.

    Raises:
        WorkflowGraphError: The document is a raw graph, or nothing survives.
    """
    return set(_core_graph(document, strip_loras))


def node_addresses(
    labels: dict[str, str], core: dict[str, str]
) -> dict[str, list[str]]:
    """Each node's parameter addresses, ``{node_id: [address, ...]}``.

    Only the addresses no other node carries are listed.

    An address names every node that carries it, so a value addressed by one
    reaches all of them. Two same-class nodes in parallel branches can share a
    slot label and a core address (the topology cannot tell them apart, only
    their widget values can), and one value copied over both is the bug. So an
    address that more than one node carries names no node, and is left out:
    those nodes keep the values they store. Core address first, as it always
    was preferred, then the slot label.

    Args:
        labels: ``{node_id: slot label}`` for every node of the graph.
        core: ``{node_id: core label}`` for the nodes the core keeps.
    """
    label_count = Counter(labels.values())
    core_count = Counter(core.values())
    found: dict[str, list[str]] = {}
    for node_id in set(labels) | set(core):
        names = []
        if node_id in core and core_count[core[node_id]] == 1:
            names.append(CORE_ADDRESS_PREFIX + core[node_id])
        label = labels.get(node_id)
        if label is not None and label_count[label] == 1:
            names.append(label)
        if names:
            found[node_id] = names
    return found


def _core_graph(document: dict, strip_loras: bool) -> dict[str, ReducedNode]:
    return _core_pass(document, strip_loras)[0]


def _core_pass(
    document: dict, strip_loras: bool, *, rule: int = _LIVE_RULE
) -> tuple[dict[str, ReducedNode], Counter, bool]:
    """:func:`_core_v2`'s answer for a whole document: the live core rule.

    A lower *rule* (2 or 3) is a retired one, kept only for the label maps of
    the data step that moved off it.
    """
    return _core_of(_reduce(document), strip_loras, rule=rule)


def _core_of(
    nodes: dict[str, ReducedNode], strip_loras: bool, *, rule: int = _LIVE_RULE
) -> tuple[dict[str, ReducedNode], Counter, bool]:
    """:func:`_core_pass` of an already reduced graph, stored or raw."""
    strip = _core_strip(strip_loras)
    if not has_sampler(nodes):
        # Every stage is an optional addition to a graph that samples. With no
        # sampler, a face detailer is what the graph does: kept as its core,
        # an upscale after it still optional. With no detailer either, the
        # upscale is the core. Kept, so the model chain is not made dead.
        groups = node_groups(nodes)
        detailer = any(
            group == FACE_DETAILER
            and not _LOADER_CLASS_RE.search(nodes[node_id].class_type)
            for node_id, group in groups.items()
        )
        strip -= {FACE_DETAILER} if detailer else {UPSCALE, FACE_DETAILER}
    return _core_v2(_strip(nodes, strip), rule=rule)


def has_sampler(nodes: dict[str, ReducedNode]) -> bool:
    """Whether a reduced graph has a sampler-class node of its own."""
    return any(_SAMPLER_CLASS_RE.search(n.class_type) for n in nodes.values())


def _core_strip(strip_loras: bool) -> set[str]:
    return {PLUMBING, UPSCALE, FACE_DETAILER} | ({LORA} if strip_loras else set())


def _core_v2(
    nodes: dict[str, ReducedNode], *, rule: int = _LIVE_RULE
) -> tuple[dict[str, ReducedNode], Counter, bool]:
    """Core rule v2's second pass over an already v1-stripped graph.

    ``(core graph, pruned classes, whether the prune was refused)``. Applied to
    the stripped graph and never to the document, so two graphs with one v1
    core have one v2 core unless the graph has no sampler (whose stages
    :func:`_core_graph` keeps): workflows only split by that and by base-model
    family (data step 8). In order:

    * string primitives (plumbing), picture filters (``POST_PROCESS``) and
      seed variance are stripped, edges re-wired through them. The filters
      and seed variance only where the graph samples: without a sampler a
      filter is what the graph does (``LoadImage -> ImageSharpen -> SaveImage``
      is not ``... ImageBlur ...``), as :func:`_core_pass` keeps a detailer;
    * **dead nodes are pruned**: every node nothing reads, unless it writes,
      shows or sends (:data:`_SINK_CLASS_RE`), repeatedly. An orphan prompt
      encoder is left-over editing, not a different workflow. **Refused** when
      it would remove every sampler the graph had (a graph whose only output
      was a stripped preview), or everything: the graph is kept whole;
    * loader variants read as the stock loader (:data:`_CANONICAL_LOADERS`).

    *rule* 3 adds :data:`_V3_PLUMBING_CLASSES` to the plumbing and
    :data:`_V3_CANONICAL_CLASSES` to the stock spellings; *rule* 4 then runs
    :func:`_core_v4` over the result, and *rule* 5 (the live rule)
    :func:`_core_v5` over that.
    """
    v3 = rule >= 3
    plumbing = _STRING_PRIMITIVE_CLASSES | (_V3_PLUMBING_CLASSES if v3 else set())
    groups = node_groups(nodes)
    for node_id, node in nodes.items():
        if node.class_type in plumbing:
            groups[node_id] = PLUMBING
        elif node.class_type in _POST_PROCESS_CLASSES:
            groups[node_id] = POST_PROCESS
    strip = (
        {PLUMBING, POST_PROCESS, SEED_VARIANCE} if has_sampler(nodes) else {PLUMBING}
    )
    kept, pruned, refused = _prune(_strip(nodes, strip, groups=groups))
    core = {
        node_id: ReducedNode(_canonical_class(n.class_type, v3), n.widgets, n.inputs)
        for node_id, n in kept.items()
    }
    if rule < 4:
        return core, pruned, refused
    core, pruned_v4, refused_v4 = _core_v4(core)
    pruned, refused = pruned + pruned_v4, refused or refused_v4
    if rule < 5:
        return core, pruned, refused
    core, pruned_v5, refused_v5 = _core_v5(core)
    return core, pruned + pruned_v5, refused or refused_v5


def _core_v5(
    nodes: dict[str, ReducedNode],
) -> tuple[dict[str, ReducedNode], Counter, bool]:
    """Core rule v5's pass, over the v4 core: the negative side is not core.

    Every link input named ``negative`` is dropped and what only it kept
    alive pruned (:func:`_prune`, with its refusal), so a graph that types a
    negative prompt and one that zeroes its positive (a distilled model at
    CFG 1, which never reads it) have one core. What the negative says is a
    prompt, which was never part of a workflow; whether a graph has a box to
    type one in is :data:`NEGATIVE_PROMPT`, which chooses the base graph.

    ponytail: by the input's name, as the trait reads it; a sampler that
    spells its negative another way keeps it on the core.
    """
    return _prune(
        {
            node_id: ReducedNode(
                node.class_type,
                node.widgets,
                tuple(edge for edge in node.inputs if edge[0] != "negative"),
            )
            for node_id, node in nodes.items()
        }
    )


def _core_v4(
    nodes: dict[str, ReducedNode],
) -> tuple[dict[str, ReducedNode], Counter, bool]:
    """Core rule v4's third pass, over the v3 core and never the document.

    So two graphs with one v3 core have one v4 core, and workflows only merge
    (data step 13). :func:`_core_v2`'s answer shape. In order:

    * filing wires are dropped (:data:`_FILING_INPUT_PREFIX`), which leaves a
      set or character loader that fed nothing else dead;
    * seed nodes (:data:`_V4_PLUMBING_CLASSES`) and **model patches** are
      stripped, edges re-wired through them. A patch is read off the wiring,
      not a class list: its one link is ``model`` and everything reading it
      reads it as ``model`` (``TeaCache``, ``CompileModel``, a shift). A
      scheduler takes a model too, but is read as ``sigmas``, and a sampler
      is never one;
    * a likeness gate is stripped where the graph samples, as a filter is;
    * a sink that saves what the graph goes on to sample is dropped
      (:func:`_saves_along_the_way`; the :data:`INTERMEDIATE_SAVE` stage where
      a sampler made its picture), and dead nodes pruned again
      (:func:`_prune`, with its refusal);
    * the PixlStash picture loader reads as ``LoadImage``, and a checkpoint
      loader nothing reads a CLIP or VAE from as ``UNETLoader``: it loads a
      model, which is all the other does.
    """
    stripped = _v4_strip(nodes)
    along_the_way, unsampled = _saves_along_the_way(stripped)
    kept, pruned, refused = _prune(
        {
            node_id: node
            for node_id, node in stripped.items()
            if node_id not in along_the_way | unsampled
        }
    )
    slots_read: dict[str, set[int]] = {}
    for node in kept.values():
        for _, source, slot in node.inputs:
            slots_read.setdefault(source, set()).add(slot)

    def stock(node_id: str, class_type: str) -> str:
        if class_type == "CheckpointLoaderSimple" and slots_read.get(node_id) == {0}:
            return "UNETLoader"
        return _V4_CANONICAL_CLASSES.get(class_type, class_type)

    return (
        {
            node_id: ReducedNode(stock(node_id, n.class_type), n.widgets, n.inputs)
            for node_id, n in kept.items()
        },
        pruned,
        refused,
    )


def _v4_strip(nodes: dict[str, ReducedNode]) -> dict[str, ReducedNode]:
    """The v3 core without filing wires, seed nodes, model patches and gates.

    :func:`_core_v4`'s first three steps, apart so the intermediate-save stage
    (:func:`intermediate_saves`) reads the graph the core drops its saves from.
    """
    nodes = {
        node_id: ReducedNode(
            node.class_type,
            node.widgets,
            tuple(
                edge
                for edge in node.inputs
                if not edge[0].startswith(_FILING_INPUT_PREFIX)
            ),
        )
        for node_id, node in nodes.items()
    }
    read_as: dict[str, set[str]] = {}
    for node in nodes.values():
        for name, source, _ in node.inputs:
            read_as.setdefault(source, set()).add(name)
    sampled = has_sampler(nodes)
    groups = node_groups(nodes)
    for node_id, node in nodes.items():
        if groups[node_id] is not None:
            # A stage or a LoRA loader the core kept is not a patch.
            continue
        patch = (
            [name for name, _, _ in node.inputs] == ["model"]
            and read_as.get(node_id) == {"model"}
            and not _SAMPLER_CLASS_RE.search(node.class_type)
        )
        gate = sampled and node.class_type in _LIKENESS_GATE_CLASSES
        if patch or gate or node.class_type in _V4_PLUMBING_CLASSES:
            groups[node_id] = PLUMBING
    return _strip(nodes, {PLUMBING}, groups=groups)


def seedvr2_upscalers(nodes: dict[str, ReducedNode]) -> set[str]:
    """The SeedVR2 nodes of a reduced graph that run it, its loaders left out.

    Any one gives the graph the :data:`UPSCALE` stage, whatever else it
    samples; :func:`node_groups` does not group them.
    """
    return {
        node_id
        for node_id, node in nodes.items()
        if SEEDVR2_CLASS_RE.match(node.class_type) and "Load" not in node.class_type
    }


def intermediate_saves(nodes: dict[str, ReducedNode]) -> set[str]:
    """The nodes of a reduced graph, raw or stored, in its intermediate-save stage.

    The saves the core drops because the graph samples their picture again
    (:func:`_saves_along_the_way`), read off the same strip as the core, so a
    graph has the stage exactly when its core lost such a save. Empty for a
    graph that does not sample.
    """
    if not has_sampler(nodes):
        return set()
    # LoRA loaders stripped, whatever the grouping does with them: a loader is
    # neither a sink nor a sampler, so kept or stepped through it changes no
    # sink's upstream samplers and the answer is the same either way.
    core = _core_of(nodes, True, rule=3)[0]
    return _saves_along_the_way(_v4_strip(core))[0]


def _saves_along_the_way(nodes: dict[str, ReducedNode]) -> tuple[set[str], set[str]]:
    """``(saves of what the graph samples again, sinks no sampler made)``.

    Neither is a result of the graph, so both are off the core. A sink whose
    upstream samplers are a strict part of another sink's saves a picture
    along the way: the :data:`INTERMEDIATE_SAVE` stage when a sampler made it
    (the picture before the second pass), plain bookkeeping when none did (a
    prompt written to a file). Two sinks of one sampler's output are both
    results, and a graph that does not sample keeps every sink.
    """
    read = {source for node in nodes.values() for _, source, _ in node.inputs}
    samplers: dict[str, set[str]] = {}
    for node_id, node in nodes.items():
        if node_id in read or not _SINK_CLASS_RE.search(node.class_type):
            continue
        seen: set[str] = set()
        stack = [source for _, source, _ in node.inputs]
        while stack:
            current = stack.pop()
            if current in seen or current not in nodes:
                continue
            seen.add(current)
            stack.extend(source for _, source, _ in nodes[current].inputs)
        samplers[node_id] = {
            i for i in seen if _SAMPLER_CLASS_RE.search(nodes[i].class_type)
        }
    dropped = {
        node_id
        for node_id, mine in samplers.items()
        if any(mine < other for other in samplers.values())
    }
    staged = {node_id for node_id in dropped if samplers[node_id]}
    return staged, dropped - staged


def _prune(
    nodes: dict[str, ReducedNode],
) -> tuple[dict[str, ReducedNode], Counter, bool]:
    """*nodes* without their dead nodes, as :func:`_core_v2` describes."""
    kept = dict(nodes)
    while True:
        read = {source for node in kept.values() for _, source, _ in node.inputs}
        dead = [
            node_id
            for node_id, node in kept.items()
            if node_id not in read and not _SINK_CLASS_RE.search(node.class_type)
        ]
        if not dead:
            break
        for node_id in dead:
            del kept[node_id]
    samplers = {i for i, n in nodes.items() if _SAMPLER_CLASS_RE.search(n.class_type)}
    refused = not kept or bool(samplers and not samplers & kept.keys())
    if refused:
        kept = nodes
    return (
        kept,
        Counter(nodes[i].class_type for i in nodes.keys() - kept.keys()),
        refused,
    )


def _canonical_class(class_type: str, v3: bool = True) -> str:
    if "Loader" in class_type:
        class_type = _LOADER_VARIANT_RE.sub("", class_type)
    if v3 and class_type in _V3_CANONICAL_CLASSES:
        return _V3_CANONICAL_CLASSES[class_type]
    return _CANONICAL_LOADERS.get(class_type, class_type)


def _strip(
    nodes: dict[str, ReducedNode],
    strip: Collection[str],
    *,
    keep_widgets: bool = False,
    groups: Optional[dict[str, Optional[str]]] = None,
) -> dict[str, ReducedNode]:
    """*nodes* without the *strip* groups, edges re-wired through them.

    *groups* overrides :func:`node_groups`, for a strip that classifies more.
    """
    groups = groups if groups is not None else node_groups(nodes)
    removed = {node_id for node_id, group in groups.items() if group in strip}

    def resolve(source: str, slot: int) -> Optional[tuple[str, int]]:
        for _ in range(_MAX_THROUGH_HOPS):
            if source not in removed:
                return source, slot
            node = nodes[source]
            name = _through_input(node, groups[source], slot)
            edge = next((e for e in node.inputs if e[0] == name), None)
            if edge is None:
                return None
            source, slot = edge[1], edge[2]
        raise WorkflowGraphError(
            f"re-wiring through stripped nodes did not end after {_MAX_THROUGH_HOPS} hops"
        )

    kept: dict[str, ReducedNode] = {}
    for node_id, node in nodes.items():
        if node_id in removed:
            continue
        inputs = []
        for name, source, slot in node.inputs:
            resolved = resolve(source, slot)
            if resolved is not None:
                inputs.append((name, resolved[0], resolved[1]))
        kept[node_id] = ReducedNode(
            node.class_type,
            node.widgets if keep_widgets else (),
            tuple(sorted(inputs)),
        )
    if not kept:
        raise WorkflowGraphError("nothing is left of the graph once stripped")
    return kept


def workflow_type(document: dict) -> Optional[str]:
    """What kind of picture the workflow makes, from its node classes.

    One of ``video``, ``outpaint``, ``inpaint``, ``upscale``, ``img2img``,
    ``txt2img``, tested in that order (a picture upscaled by SeedVR2 alone is
    ``upscale``, :func:`_samples_only_seedvr2`): a graph that saves a video is a video
    workflow whatever it starts from (an empty video latent would otherwise
    read as ``txt2img``, a start frame as ``img2img``), an outpaint graph also
    encodes for inpaint, and an img2img graph may still carry an empty latent.
    ``None`` when none applies. A picture source is whatever ``workflow_io``
    calls a picture loader, the PixlStash one included.
    """
    return reduced_workflow_type(_reduce(document))


# What makes a graph read as outpaint, and as inpaint: the node that pads the
# picture, and the three that take a mask into the sampling.
OUTPAINT_PAD = "ImagePadForOutpaint"
MASK_NODES = frozenset(
    {"VAEEncodeForInpaint", "InpaintModelConditioning", "SetLatentNoiseMask"}
)


def saves_video(class_type: str) -> bool:
    """Whether a node of this class writes a video or an animation."""
    return bool(_VIDEO_OUTPUT_RE.search(class_type))


def reduced_workflow_type(nodes: dict[str, ReducedNode]) -> Optional[str]:
    """:func:`workflow_type` of an already reduced graph, raw or stored.

    It reads class types and edges only, so a manual workflow's raw graph
    (``reduce_api_graph`` / ``reduce_ui_graph``) answers as its stored
    document would.
    """
    classes = {node.class_type for node in nodes.values()}
    if any(saves_video(cls) for cls in classes):
        return "video"
    if OUTPAINT_PAD in classes:
        return "outpaint"
    if classes & MASK_NODES:
        return "inpaint"
    has_picture_input = any(is_picture_loader(cls) for cls in classes)
    if has_picture_input and _samples_only_seedvr2(nodes):
        return "upscale"
    has_sampler = any(_SAMPLER_CLASS_RE.search(cls) for cls in classes)
    if (
        has_picture_input
        and classes & {"UpscaleModelLoader", "ImageUpscaleWithModel"}
        and not has_sampler
    ):
        return "upscale"
    if any(
        node.class_type == "VAEEncode" and fed_by_picture(node_id, nodes)
        for node_id, node in nodes.items()
    ):
        return "img2img"
    # Unanchored: `SDXL Quick Empty Latent (WLSH)` starts from nothing too.
    if any(re.search(r"Empty.*Latent", cls) for cls in classes):
        return "txt2img"
    return None


# What a shipped graph says it is where its nodes cannot: a face detailer is
# built as an inpaint graph (it crops to the run's selection and redraws it),
# so its file says ``"pixlstash_workflow_type": "detailer"``. Only the types
# listed here can be declared; any other value is ignored. Submissions strip
# every ``pixlstash_`` key, so a picture's own graph never carries it.
DECLARED_TYPE_KEY = "pixlstash_workflow_type"
DETAILER = "detailer"
_DECLARABLE_TYPES = frozenset({DETAILER})


def declared_workflow_type(graph: object) -> Optional[str]:
    """The type *graph* (a parsed file) declares, or ``None``."""
    value = graph.get(DECLARED_TYPE_KEY) if isinstance(graph, dict) else None
    # A string first: a list or a dict is unhashable and would raise.
    return value if isinstance(value, str) and value in _DECLARABLE_TYPES else None


# Where an edit model takes the picture it is to keep: Flux's
# ``ReferenceLatent``, the Qwen and MOSS edit encoders' image inputs, and
# Qwen-Image 2.1's encoder, which edits without "Edit" in its name, and
# MiniMax H3's reference encoder, whose conditioning a still is drawn from too,
# and MiniMax H3 Image's, which edits and draws alike.
_REFERENCE_INPUT_RE = re.compile(
    r"^ReferenceLatent$|^TextEncode.*ImageEdit|^TextEncodeQwenImage21$"
    r"|^MiniMaxH3ReferenceToVideo$|^MiniMaxH3ImageConditioning$"
)

# The ComfyUI-PixlStash encoder that reads a character sheet's layout prompt
# as regions, so a model other than MOSS-Image draws the sheet's grid.
SHEET_LAYOUT_ENCODER = "PixlStashLayoutTextEncode"


def draws_sheet_layout(nodes: dict[str, ReducedNode]) -> bool:
    """Whether the graph encodes its prompt with :data:`SHEET_LAYOUT_ENCODER`."""
    return any(node.class_type == SHEET_LAYOUT_ENCODER for node in nodes.values())


def reference_input_count(nodes: dict[str, ReducedNode]) -> int:
    """How many pictures the graph reads as a reference rather than as its canvas.

    The picture loaders feeding an edit model's reference input
    (:data:`_REFERENCE_INPUT_RE`), when every sampler starts from an empty
    latent: the picture is read and the canvas is not the picture, so a run
    can draw at a size of its own. A loader feeding anything else (a
    ControlNet's pose, a mask) is not a reference. ``0`` for a graph whose
    sampler starts from the picture's own latent, and for any type but
    ``txt2img`` / ``img2img``. :func:`reduced_workflow_type` cannot say this:
    an edit graph that encodes its reference for ``ReferenceLatent`` reads
    ``img2img`` whatever its sampler starts from.
    """
    if reduced_workflow_type(nodes) not in ("txt2img", "img2img"):
        return 0
    starts = [source for _sampler, source in sampler_starts(nodes)]
    if not starts or not all(starts_empty(source, nodes) for source in starts):
        return 0
    seen, stack = set(), reference_nodes(nodes)
    while stack:
        current = stack.pop()
        if current in seen or current not in nodes:
            continue
        seen.add(current)
        stack.extend(source for _name, source, _slot in nodes[current].inputs)
    return sum(is_picture_loader(nodes[node_id].class_type) for node_id in seen)


def reference_nodes(nodes: dict[str, ReducedNode]) -> list[str]:
    """The nodes an edit model takes the picture it is to keep through."""
    return [
        node_id
        for node_id, node in nodes.items()
        if _REFERENCE_INPUT_RE.search(node.class_type)
    ]


def sampler_starts(nodes: dict[str, ReducedNode]) -> list[tuple[str, str]]:
    """``(sampler, the node its latent_image comes from)`` for every sampler."""
    return [
        (node_id, source)
        for node_id, node in nodes.items()
        if _SAMPLER_CLASS_RE.search(node.class_type)
        for name, source, _slot in node.inputs
        if name == "latent_image"
    ]


def starts_empty(node_id: str, nodes: dict[str, ReducedNode]) -> bool:
    """Whether the latent *node_id* makes comes from an empty one and no picture.

    An empty latent ends the walk, so one sized from the picture
    (``GetImageSize``) still counts; a sampler is followed through its own
    ``latent_image`` only, since its conditioning is where a reference goes.
    """
    seen, stack, empty = set(), [node_id], False
    while stack:
        current = stack.pop()
        if current in seen or current not in nodes:
            continue
        seen.add(current)
        node = nodes[current]
        if is_picture_loader(node.class_type):
            return False
        if re.search(r"Empty.*Latent", node.class_type):
            empty = True
            continue
        sampler = bool(_SAMPLER_CLASS_RE.search(node.class_type))
        stack.extend(
            source
            for name, source, _slot in node.inputs
            if not sampler or name == "latent_image"
        )
    return empty


def _samples_only_seedvr2(nodes: dict[str, ReducedNode]) -> bool:
    """Whether SeedVR2 is the only model this graph samples with (#1939).

    It is when the graph runs SeedVR2 and every node taking a ``positive``
    conditioning takes it from a SeedVR2 node, as ComfyUI's own template's
    sampler does from ``SeedVR2Conditioning``; the SeedVR2 pack's upscaler
    samples inside itself and takes none. A graph that also samples another
    model with a prompt is that pass's type, and has upscaling.
    """
    seedvr2 = {
        node_id
        for node_id, node in nodes.items()
        if SEEDVR2_CLASS_RE.match(node.class_type)
    }
    return bool(seedvr2) and all(
        source in seedvr2
        for node in nodes.values()
        for name, source, _slot in node.inputs
        if name == "positive"
    )


# A video workflow by what it starts from. Not a :func:`workflow_type`: the
# card, its name and the grid's filter say "Video" for both.
TEXT_TO_VIDEO = "txt2vid"
IMAGE_TO_VIDEO = "img2vid"


def match_type(workflow_type: Optional[str], class_types) -> Optional[str]:
    """*workflow_type*, with ``video`` told apart by what the graph starts from.

    What a set of models is matched to a workflow by: a model made to continue
    a picture into a video does not load where one made to start from the
    prompt does, and the type alone calls both ``video``. ``img2vid`` when a
    node of *class_types* loads a picture, ``txt2vid`` when none does; every
    other type as it is.
    """
    if workflow_type != "video":
        return workflow_type
    return (
        IMAGE_TO_VIDEO
        if any(is_picture_loader(cls) for cls in class_types)
        else TEXT_TO_VIDEO
    )


def fed_by_picture(node_id: str, nodes: dict[str, ReducedNode]) -> bool:
    seen, stack = set(), [node_id]
    while stack:
        current = stack.pop()
        if current in seen or current not in nodes:
            continue
        seen.add(current)
        if is_picture_loader(nodes[current].class_type):
            return True
        stack.extend(source for _, source, _ in nodes[current].inputs)
    return False
