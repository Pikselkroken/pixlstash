"""Workflow cards and automatic stacks derived from stored graphs (v1.12 B1).

Every stacking case in the user plan §2 is a pair: two workflows, and whether
they share a card (``workflow_key``) and a stack (``core_hash``).
"""

import hashlib
import json
from pathlib import Path

import pytest

from pixlstash.hub.workflow_group_convert import (
    _core_strip_v1,
    _core_strip_v2,
    _core_strip_v3,
    _core_strip_v4,
)
from pixlstash.services.workflow_hash import (
    WorkflowGraphError,
    graph_key,
    structural_document,
    structural_hash,
    topology_hash,
)
from pixlstash.services.workflow_identity import (
    FACE_DETAILER,
    INTERMEDIATE_SAVE,
    LIKENESS_GATE,
    MODEL_PER_PASS,
    NEGATIVE_PROMPT,
    RECIPE,
    REFINE,
    SEED_VARIANCE,
    STRUCTURAL,
    TWO_PASS,
    UPSCALE,
    core_hash,
    core_node_labels,
    graph_traits,
    guess_mark,
    slots,
    special_groups,
    upscale_kinds,
    workflow_key,
    workflow_type,
)
from pixlstash.services.workflow_identity import _SINK_CLASS_RE
from pixlstash.services import workflow_identity as identity
from tests.workflow_graphs import (
    CORE_V2_TWINS,
    CORE_V3_TWINS,
    CORE_V4_TWINS,
    FIRST_PASS_SAVE,
    GATED,
    advanced_sampler,
    make_graph,
    make_node,
    positive_through,
    sampler_fed,
    second_pass,
    seedvr2_upscale,
    split_loaders,
)


def _doc(graph: dict) -> dict:
    # Round-tripped through JSON, as the hub stores it.
    return json.loads(json.dumps(structural_document(graph)))


def _key(graph: dict) -> str:
    doc = _doc(graph)
    found = slots(doc)
    structural = set()
    for slot in found:
        if slot.is_lora and slot.node_id in _lora_files(graph):
            if guess_mark(_lora_files(graph)[slot.node_id]) == STRUCTURAL:
                structural.add(slot.label)
    return workflow_key(topology_hash(graph), found, structural)


def _lora_files(graph: dict) -> dict:
    return {
        node_id: node["inputs"]["lora_name"]
        for node_id, node in graph.items()
        if "lora_name" in node["inputs"]
    }


def _renumbered(graph: dict) -> dict:
    """The same graph with every node id changed and the keys reordered."""
    ids = {old: f"n{i}" for i, old in enumerate(reversed(list(graph)))}
    out = {}
    for old in reversed(list(graph)):
        node = graph[old]
        inputs = {
            name: [ids[v[0]], v[1]] if isinstance(v, list) and v[0] in ids else v
            for name, v in node["inputs"].items()
        }
        out[ids[old]] = {"class_type": node["class_type"], "inputs": inputs}
    return out


# ── cards: workflow_key ─────────────────────────────────────────────────────


def test_a_different_checkpoint_is_a_different_workflow_in_the_same_stack():
    a, b = make_graph(ckpt="base.safetensors"), make_graph(ckpt="other.safetensors")
    assert _key(a) != _key(b)
    assert core_hash(_doc(a)) == core_hash(_doc(b))


def _with_companions(vae: str, clip: str) -> dict:
    """A graph whose VAE and text encoder load from their own loaders."""
    return make_graph(
        extra={
            "8": make_node("VAELoader", vae_name=vae),
            "9": make_node("CLIPLoader", clip_name=clip, type="flux2"),
            "2": make_node("CLIPTextEncode", text="a cat", clip=["9", 0]),
            "6": make_node("VAEDecode", samples=["5", 0], vae=["8", 0]),
        }
    )


@pytest.mark.parametrize(
    "a, b",
    [
        (
            ("ae.safetensors", "t5.safetensors"),
            ("other_vae.safetensors", "t5.safetensors"),
        ),
        (("ae.safetensors", "t5.safetensors"), ("ae.safetensors", "qwen.safetensors")),
    ],
    ids=["vae", "text_encoder"],
)
def test_a_different_companion_file_is_a_different_workflow_in_the_same_stack(a, b):
    # Clone with new models re-keys on the VAE and text encoder too, not only
    # the checkpoint: otherwise the clone would land on the original's card.
    first, second = _with_companions(*a), _with_companions(*b)
    assert _key(first) != _key(second)
    assert core_hash(_doc(first)) == core_hash(_doc(second))


def test_a_character_lora_is_part_of_the_recipe_not_the_workflow():
    a = make_graph(loras=("alice_character.safetensors",))
    b = make_graph(loras=("bob_character.safetensors",))
    assert _key(a) == _key(b)


def test_a_speed_lora_is_part_of_the_workflow():
    a = make_graph(loras=("sdxl_lightning_4step.safetensors",))
    b = make_graph(loras=("hyper-sdxl-8steps.safetensors",))
    assert _key(a) != _key(b)


def test_flipping_a_mark_regroups_the_card():
    graph = make_graph(loras=("anything.safetensors",))
    doc = _doc(graph)
    found = slots(doc)
    lora_labels = {s.label for s in found if s.is_lora}
    assert lora_labels
    as_recipe = workflow_key(topology_hash(graph), found, set())
    as_structural = workflow_key(topology_hash(graph), found, lora_labels)
    assert as_recipe != as_structural


def test_the_input_picture_is_not_part_of_the_workflow():
    a = make_graph(img2img=True, input_picture="first.png")
    b = make_graph(img2img=True, input_picture="second.png")
    assert _key(a) == _key(b)


def test_keys_ignore_node_ids_and_key_order():
    graph = make_graph(loras=("sdxl_lightning_4step.safetensors",), upscale=True)
    other = _renumbered(graph)
    assert _key(graph) == _key(other)
    assert core_hash(_doc(graph)) == core_hash(_doc(other))
    assert [s.label for s in slots(_doc(graph))] == [
        s.label for s in slots(_doc(other))
    ]


def test_slots_name_models_by_reference_never_by_filename():
    doc = _doc(make_graph(loras=("alice_character.safetensors",)))
    found = slots(doc)
    assert {s.widget for s in found} == {"ckpt_name", "lora_name"}
    assert all(s.asset.startswith("asset:") for s in found)
    assert "alice" not in json.dumps([s.__dict__ for s in found])


@pytest.mark.parametrize(
    "filename, mark",
    [
        ("sdxl_lightning_4step_lora.safetensors", STRUCTURAL),
        ("Hyper-SD15-8steps.safetensors", STRUCTURAL),
        ("lcm-lora-sdxl.safetensors", STRUCTURAL),
        ("z_image_turbo_distill.safetensors", STRUCTURAL),
        ("wan_4steps.safetensors", STRUCTURAL),
        ("wan2.1_lightx2v_cfg_step_distill.safetensors", STRUCTURAL),
        ("causvid_14b.safetensors", STRUCTURAL),
        ("sdxl_flash.safetensors", STRUCTURAL),
        ("alice_character_v2.safetensors", RECIPE),
        ("hyperrealism_style.safetensors", RECIPE),
        ("hyper_detailed_skin.safetensors", RECIPE),
        ("turbocharged_cars.safetensors", RECIPE),
        ("superturbo_style.safetensors", RECIPE),
        ("alice_3000steps.safetensors", RECIPE),
        ("alice-v2-1500-steps.safetensors", RECIPE),
    ],
)
def test_guess_mark(filename, mark):
    assert guess_mark(filename) == mark


# ── stacks: core_hash ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "variant",
    [
        {"preview": True},
        {"upscale": True},
        {"face_detailer": True},
        {"hires": True},
        {"loras": ("alice_character.safetensors",)},
    ],
    ids=["preview", "upscale", "face-detailer", "hires-fix", "lora"],
)
def test_plumbing_and_post_processing_stack_with_the_plain_workflow(variant):
    plain, member = make_graph(), make_graph(**variant)
    assert topology_hash(plain) != topology_hash(member)
    assert core_hash(_doc(plain)) == core_hash(_doc(member))


def _core_label(graph: dict, node_id: str) -> str:
    return core_node_labels(_doc(graph))[node_id]


@pytest.mark.parametrize(
    "variant",
    [
        {"face_detailer": True},
        {"loras": ("a.safetensors",)},
        {"loras": ("a.safetensors", "b.safetensors", "c.safetensors")},
        {"loras": ("a.safetensors",), "face_detailer": True, "upscale": True},
    ],
    ids=["detailer", "one-lora", "three-loras", "all-of-it"],
)
def test_core_labels_agree_across_the_members_of_one_workflow(variant):
    """The core address (#1622): one label per node across every member.

    A slot label changes the moment a node is added anywhere, so it cannot
    address "the sampler" across a workflow's topologies; the label on the
    stripped core graph can. Asserted against a one-LoRA member as well as the
    plain graph, because 1 vs 3 LoRA loaders is the case the issue names.
    """
    one_lora, member = make_graph(loras=("a.safetensors",)), make_graph(**variant)
    assert core_hash(_doc(one_lora)) == core_hash(_doc(member))
    for node_id in ("1", "4", "5"):  # checkpoint loader, latent, sampler
        assert _core_label(one_lora, node_id) == _core_label(member, node_id)
        assert _core_label(make_graph(), node_id) == _core_label(member, node_id)


def test_core_labels_tell_the_nodes_of_one_graph_apart_and_skip_stripped_ones():
    """A shared label that named every node would pass the test above."""
    graph = make_graph(loras=("a.safetensors",), face_detailer=True)
    labels = core_node_labels(_doc(graph))
    assert len({labels["1"], labels["4"], labels["5"]}) == 3
    # Stripped: LoRA loader, detailer and its detector have no core address.
    assert not {"L0", "30", "31"} & set(labels)


# ── core rule v2: what the second pass strips ─────────────────────────────


@pytest.mark.parametrize("pair", CORE_V2_TWINS.values(), ids=CORE_V2_TWINS.keys())
def test_core_v2_stacks_a_graph_with_its_clean_twin(pair):
    """Left-over nodes, film grain, a loader variant or seed variance: one core."""
    clean, member = make_graph(extra=pair[0]), make_graph(extra=pair[1])
    assert topology_hash(clean) != topology_hash(member)
    assert core_hash(_doc(clean)) == core_hash(_doc(member))
    for node_id in ("1", "4", "5", "6", "7"):
        assert _core_label(clean, node_id) == _core_label(member, node_id)


def test_the_prune_is_refused_when_it_would_take_every_sampler():
    """A graph whose only output was a (stripped) preview keeps its sampler."""
    previewed = make_graph(preview=True)
    # The only save left saves an input: the prune would keep that and nothing
    # else, which is what the guard is for.
    previewed["7"] = make_node("SaveImage", images=["60", 0])
    previewed["60"] = make_node("LoadImage", image="in.png")
    labels = core_node_labels(_doc(previewed))
    assert {"5", "6"} <= set(labels), "the only sampler was pruned"
    # Refused whole: the orphan encoder beside it is kept too.
    orphan = dict(previewed, **CORE_V2_TWINS["orphan-encoder"][1])
    assert "97" in core_node_labels(_doc(orphan))
    assert core_hash(_doc(orphan)) != core_hash(_doc(previewed))


def test_a_dead_node_that_is_not_the_last_sampler_is_pruned():
    extra = {
        "97": make_node(
            "KSampler", model=["1", 0], positive=["2", 0], latent_image=["4", 0]
        )
    }
    assert "97" not in core_node_labels(_doc(make_graph(extra=extra)))


def _detailer_only(flux: bool) -> dict:
    """A FaceDetailer over an input picture, with no sampler of its own."""
    g = {
        "1": make_node("UNETLoader", unet_name="model.safetensors"),
        "3": make_node("VAELoader", vae_name="ae.safetensors"),
        "6": make_node("LoadImage", image="in.png"),
        "30": make_node("UltralyticsDetectorProvider", model_name="face_yolo.pt"),
        "7": make_node("SaveImage", images=["31", 0], filename_prefix="out"),
    }
    model = ["1", 0]
    if flux:
        g["2"] = make_node("DualCLIPLoader", clip_name1="t5.safetensors", type="flux")
        g["4"] = make_node("CLIPTextEncode", text="a face", clip=["2", 0])
        g["5"] = make_node("FluxGuidance", conditioning=["4", 0], guidance=3.5)
        positive = ["5", 0]
    else:
        g["2"] = make_node(
            "CLIPLoader", clip_name="qwen_3_4b.safetensors", type="lumina2"
        )
        g["4"] = make_node("CLIPTextEncode", text="a face", clip=["2", 0])
        g["8"] = make_node("ModelSamplingAuraFlow", model=["1", 0], shift=3)
        model, positive = ["8", 0], ["4", 0]
    g["31"] = make_node(
        "FaceDetailer",
        image=["6", 0],
        model=model,
        clip=["2", 0],
        vae=["3", 0],
        positive=positive,
        negative=["4", 0],
        bbox_detector=["30", 0],
    )
    return g


UPSCALE_ONLY = {
    "6": make_node("LoadImage", image="in.png"),
    "40": make_node("UpscaleModelLoader", model_name="4x.pth"),
    "41": make_node("ImageUpscaleWithModel", upscale_model=["40", 0], image=["6", 0]),
    "7": make_node("SaveImage", images=["41", 0], filename_prefix="out"),
}


def _upscaled(graph: dict) -> dict:
    """*graph* with a model upscale between its last stage and the save."""
    graph = dict(graph)
    graph["40"] = make_node("UpscaleModelLoader", model_name="4x.pth")
    graph["41"] = make_node(
        "ImageUpscaleWithModel", upscale_model=["40", 0], image=["31", 0]
    )
    graph["7"] = make_node("SaveImage", images=["41", 0], filename_prefix="out")
    return graph


def test_a_graph_with_no_sampler_keeps_what_it_does_as_its_core():
    """With a sampler every stage is optional; without one, a detailer is the
    core and an upscale after it optional; with neither, the upscale is.

    Stripped as optional additions, all three were a picture loader feeding a
    save, and their model chains dead nodes to prune.
    """
    cores = {
        core_hash(_doc(graph))
        for graph in (UPSCALE_ONLY, _detailer_only(True), _detailer_only(False))
    }
    assert len(cores) == 3
    flux_labels = core_node_labels(_doc(_detailer_only(True)))
    assert {"1", "2", "5", "31"} <= set(flux_labels), "the model chain was pruned"
    upscale_labels = core_node_labels(_doc(UPSCALE_ONLY))
    assert {"40", "41"} <= set(upscale_labels), "the upscale-only core is empty"
    # A detailer-only graph with an upscale after it is the same workflow.
    upscaled = _upscaled(_detailer_only(True))
    assert core_hash(_doc(upscaled)) == core_hash(_doc(_detailer_only(True)))
    assert not {"40", "41"} & set(core_node_labels(_doc(upscaled)))
    assert core_hash(_doc(upscaled)) != core_hash(_doc(UPSCALE_ONLY))
    # With a sampler, the detailer and the upscale are both optional stages.
    assert core_hash(_doc(make_graph(face_detailer=True))) == core_hash(
        _doc(make_graph())
    )
    assert core_hash(_doc(make_graph(face_detailer=True, upscale=True))) == core_hash(
        _doc(make_graph())
    )


def test_the_sink_rule_keeps_named_outputs_and_savers_but_not_conditioning():
    """Anchored (#1696): `ConditioningCombine` is not a sink, but a node named
    as an output or a saver still is, so its workflow keeps its last node."""
    for sink in ("SaveImage", "ImageSaver", "ImageOutput", "VHS_VideoCombine"):
        assert _SINK_CLASS_RE.search(sink), sink
    for middle in ("ConditioningCombine", "ImageCompositeMasked", "OutputSwitch"):
        assert not _SINK_CLASS_RE.search(middle), middle


def test_sampler_less_filter_workflows_keep_their_filter_as_their_core():
    """Without a sampler the filter is the workflow (#1696): a sharpen and a
    blur over an input picture are two workflows, never one."""

    def filtered(cls: str) -> dict:
        return {
            "6": make_node("LoadImage", image="in.png"),
            "8": make_node(cls, image=["6", 0]),
            "7": make_node("SaveImage", images=["8", 0], filename_prefix="out"),
        }

    assert core_hash(_doc(filtered("ImageSharpen"))) != core_hash(
        _doc(filtered("ImageBlur"))
    )
    assert "8" in core_node_labels(_doc(filtered("ImageSharpen")))


def test_seed_variance_is_a_stage_the_card_has():
    member = _doc(make_graph(extra=CORE_V2_TWINS["seed-variance"][1]))
    assert special_groups(member) == (SEED_VARIANCE,)


def test_core_v2_is_a_function_of_the_v1_core():
    """Many-to-one: graphs sharing a v1 core share a v2 core (data step 8)."""
    graphs = [
        make_graph(**variant, extra=extra)
        for variant in ({}, {"preview": True}, {"upscale": True}, {"loras": ("a",)})
        for extra in [None, *(twin for pair in CORE_V2_TWINS.values() for twin in pair)]
    ]
    # A node read only by a preview (which v1 strips) and the same node read by
    # nothing have one v1 core: pruning before the strip would split them.
    shown = {"80": make_node("LoadImage", image="x.png")}
    graphs += [
        make_graph(extra=shown),
        make_graph(
            extra=dict(shown, **{"81": make_node("PreviewImage", images=["80", 0])})
        ),
    ]
    v2_of_v1: dict[str, set[str]] = {}
    for graph in graphs:
        doc = _doc(graph)
        v2_of_v1.setdefault(graph_key(_core_strip_v1(doc)), set()).add(core_hash(doc))
    assert len(v2_of_v1) > 1
    assert all(len(v2) == 1 for v2 in v2_of_v1.values())


# ── core rule v3: primitives, previews and model patches (#1719) ──────────


@pytest.mark.parametrize("pair", CORE_V3_TWINS.values(), ids=CORE_V3_TWINS.keys())
def test_core_v3_stacks_a_graph_with_its_clean_twin(pair):
    clean, member = make_graph(extra=pair[0]), make_graph(extra=pair[1])
    assert topology_hash(clean) != topology_hash(member)
    assert core_hash(_doc(clean)) == core_hash(_doc(member))
    for node_id in ("1", "4", "5", "6", "7"):
        assert _core_label(clean, node_id) == _core_label(member, node_id)


def test_core_v3_keeps_a_second_pass_apart():
    """Two chained advanced samplers split by step are not the one-pass graph."""
    first = advanced_sampler(start_at_step=0, end_at_step=10)
    second = advanced_sampler(latent_image=["5", 0], start_at_step=10)
    one = make_graph(extra={"5": advanced_sampler()})
    two = make_graph(
        extra={
            "5": first,
            "8": second,
            "6": make_node("VAEDecode", samples=["8", 0], vae=["1", 2]),
        }
    )
    assert core_hash(_doc(one)) != core_hash(_doc(two))


def test_core_v3_keeps_one_and_two_reference_edits_apart():
    def edit(references: int) -> dict:
        extra, conditioning = {}, ["2", 0]
        for i in range(references):
            node_id = f"4{i}"
            extra[node_id] = make_node(
                "ReferenceLatent", conditioning=conditioning, latent=["4", 0]
            )
            conditioning = [node_id, 0]
        sampler = make_graph()["5"]
        sampler["inputs"]["positive"] = conditioning
        return make_graph(extra=dict(extra, **{"5": sampler}))

    assert core_hash(_doc(edit(1))) != core_hash(_doc(edit(2)))


def test_core_v3_is_a_function_of_the_v2_core():
    """Many-to-one: graphs sharing a v2 core share a v3 core (data step 10)."""
    twins = [*CORE_V2_TWINS.values(), *CORE_V3_TWINS.values()]
    graphs = [
        make_graph(**variant, extra=extra)
        for variant in ({}, {"preview": True}, {"upscale": True}, {"loras": ("a",)})
        for extra in [None, *(twin for pair in twins for twin in pair)]
    ]
    v3_of_v2: dict[str, set[str]] = {}
    for graph in graphs:
        doc = _doc(graph)
        v3_of_v2.setdefault(graph_key(_core_strip_v2(doc)), set()).add(core_hash(doc))
    assert len(v3_of_v2) > 1
    assert all(len(v3) == 1 for v3 in v3_of_v2.values())


# ── core rule v4: filing wires, patches, gates and saves along the way ────


@pytest.mark.parametrize("pair", CORE_V4_TWINS.values(), ids=CORE_V4_TWINS.keys())
def test_core_v4_stacks_a_graph_with_its_clean_twin(pair):
    clean, member = make_graph(extra=pair[0]), make_graph(extra=pair[1])
    assert topology_hash(clean) != topology_hash(member)
    assert core_hash(_doc(clean)) == core_hash(_doc(member))
    for node_id in ("1", "4", "5", "6", "7"):
        assert _core_label(clean, node_id) == _core_label(member, node_id)
    assert "90" not in core_node_labels(_doc(member))


def test_core_v4_reads_the_library_picture_loader_as_load_image():
    """One edit graph, whichever node hands it the picture and files the result."""
    plain = make_graph(img2img=True)
    library = make_graph(
        img2img=True,
        extra={
            "90": make_node("PixlStashSetLoader", set_id=1),
            "10": make_node(
                "PixlStashPictureLoader",
                picture_ids="5",
                pixlstash_project=["90", 0],
                pixlstash_set=["90", 1],
            ),
            "7": make_node(
                "SaveImage",
                images=["6", 0],
                filename_prefix="out",
                pixlstash_project=["10", 2],
                pixlstash_set=["10", 3],
            ),
        },
    )
    assert core_hash(_doc(plain)) == core_hash(_doc(library))
    assert _core_label(plain, "10") == _core_label(library, "10")
    # The picture is still what the graph starts from.
    assert workflow_type(_doc(library)) == "img2img"
    assert core_hash(_doc(library)) != core_hash(_doc(make_graph()))


def test_core_v4_reads_a_model_only_checkpoint_loader_as_a_unet_loader():
    unet = split_loaders(make_node("UNETLoader", unet_name="base.safetensors"))
    checkpoint = split_loaders(
        make_node("CheckpointLoaderSimple", ckpt_name="base.safetensors")
    )
    assert core_hash(_doc(unet)) == core_hash(_doc(checkpoint))
    assert _core_label(unet, "1") == _core_label(checkpoint, "1")
    # The negative: a checkpoint whose VAE is read is a checkpoint still.
    own_vae = split_loaders(
        make_node("CheckpointLoaderSimple", ckpt_name="base.safetensors"), vae=("1", 2)
    )
    unet_vae = split_loaders(make_node("UNETLoader", unet_name="base.safetensors"))
    unet_vae["6"]["inputs"]["vae"] = ["1", 2]
    assert core_hash(_doc(own_vae)) != core_hash(_doc(unet_vae))


def test_core_v4_keeps_a_node_that_only_takes_a_model_but_is_not_a_patch():
    """A scheduler has one link, `model`, and is read as `sigmas`: real work."""
    scheduled = make_graph(
        extra=sampler_fed(
            "sigmas", "90", make_node("BasicScheduler", model=["1", 0], steps=20)
        )
    )
    assert core_hash(_doc(scheduled)) != core_hash(_doc(make_graph()))
    assert "90" in core_node_labels(_doc(scheduled))
    # Nor is a sampler, however little of it is wired.
    chained = {
        "1": make_node("CheckpointLoaderSimple", ckpt_name="base.safetensors"),
        "3": make_node("KSampler", model=["1", 0]),
        "4": make_node("KSampler", model=["3", 0]),
        "5": make_node("SaveImage", images=["4", 0]),
    }
    assert "3" in core_node_labels(_doc(chained))


def _gate_only(*, gated: bool) -> dict:
    graph = {
        "1": make_node("LoadImage", image="in.png"),
        "3": make_node("SaveImage", images=["1", 0], filename_prefix="out"),
    }
    if gated:
        graph["2"] = make_node("PixlStashPictureLikenessGate", image=["1", 0])
        graph["3"] = make_node("SaveImage", images=["2", 1], filename_prefix="out")
    return graph


def test_core_v4_keeps_a_gate_in_a_graph_that_does_not_sample():
    """Without a sampler the gate is what the graph does, as a filter is."""
    assert core_hash(_doc(_gate_only(gated=True))) != core_hash(
        _doc(_gate_only(gated=False))
    )


def test_core_v4_drops_a_save_of_what_the_graph_samples_again():
    two_pass = second_pass(("5", 0))
    plain = make_graph(extra=two_pass)
    saved = make_graph(extra={**two_pass, **FIRST_PASS_SAVE})
    assert topology_hash(plain) != topology_hash(saved)
    assert core_hash(_doc(plain)) == core_hash(_doc(saved))
    assert not {"70", "71"} & set(core_node_labels(_doc(saved)))
    # The negatives: it is still two passes, and a second save of the SAME
    # sampler's picture is a result, not a save along the way.
    assert core_hash(_doc(saved)) != core_hash(_doc(make_graph()))
    twice = make_graph(
        extra={"71": make_node("SaveImage", images=["6", 0], filename_prefix="b")}
    )
    assert core_hash(_doc(twice)) != core_hash(_doc(make_graph()))
    assert "71" in core_node_labels(_doc(twice))


def test_an_intermediate_save_is_a_stage_the_card_has():
    """What the core drops, the card offers: on or off in the default recipe."""
    two_pass = second_pass(("5", 0))
    saved = make_graph(extra={**two_pass, **FIRST_PASS_SAVE})
    assert special_groups(_doc(saved)) == (INTERMEDIATE_SAVE,)
    # Beside the other stages, in the order the rows list them.
    assert special_groups(
        _doc(make_graph(upscale=True, extra={**two_pass, **FIRST_PASS_SAVE}))
    ) == (UPSCALE, INTERMEDIATE_SAVE)
    # The negatives: two passes with one save, and a save of a picture no
    # sampler made, which the core drops without calling it a stage.
    assert special_groups(_doc(make_graph(extra=two_pass))) == ()
    loaded = {
        "80": make_node("LoadImage", image="in.png"),
        "81": make_node("SaveImage", images=["80", 0], filename_prefix="copy"),
    }
    assert special_groups(_doc(make_graph(extra=loaded))) == ()
    assert core_hash(_doc(make_graph(extra=loaded))) == core_hash(_doc(make_graph()))


def test_upscale_kinds_say_how_the_stage_upscales():
    def kinds(**extra) -> tuple:
        return upscale_kinds(_doc(make_graph(extra=extra)))

    assert upscale_kinds(_doc(make_graph())) == ()
    assert upscale_kinds(_doc(make_graph(upscale=True))) == ("model",)
    assert upscale_kinds(_doc(make_graph(hires=True))) == ("latent",)
    assert kinds(**{"40": make_node("ImageScaleBy", image=["6", 0])}) == ("resize",)
    # The resize that fits the input picture to the model is not the stage.
    assert upscale_kinds(_doc(make_graph(img2img=True))) == ()
    # A latent upscale sized off the input picture is still a hires fix.
    sized = {
        "22": make_node("GetImageSize", image=["10", 0]),
        "20": make_node(
            "LatentUpscale", samples=["5", 0], width=["22", 0], height=["22", 1]
        ),
    }
    hires = make_graph(img2img=True, hires=True, extra=sized)
    assert upscale_kinds(_doc(hires)) == ("latent",)
    ultimate = {
        "40": make_node("UpscaleModelLoader", model_name="4x.pth"),
        "41": make_node("UltimateSDUpscale", image=["6", 0], upscale_model=["40", 0]),
    }
    assert kinds(**ultimate) == ("ultimate_sd",)
    # A 4x model scaled back down is a model upscale, not also a resize.
    scaled = {"42": make_node("ImageScaleBy", image=["41", 0])}
    assert upscale_kinds(_doc(make_graph(upscale=True, extra=scaled))) == ("model",)
    assert kinds(
        **ultimate, **{"43": make_node("LatentUpscaleBy", samples=["5", 0])}
    ) == (
        "ultimate_sd",
        "latent",
    )


def test_core_v4_is_a_function_of_the_v3_core():
    """Many-to-one: graphs sharing a v3 core share a v4 core (data step 13)."""
    twins = [*CORE_V2_TWINS.values(), *CORE_V3_TWINS.values(), *CORE_V4_TWINS.values()]
    graphs = [
        make_graph(**variant, extra=extra)
        for variant in ({}, {"preview": True}, {"upscale": True}, {"loras": ("a",)})
        for extra in [None, *(twin for pair in twins for twin in pair)]
    ]
    graphs += [make_graph(extra=second_pass(("5", 0))), _gate_only(gated=True)]
    v4_of_v3: dict[str, set[str]] = {}
    for graph in graphs:
        doc = _doc(graph)
        v4_of_v3.setdefault(graph_key(_core_strip_v3(doc)), set()).add(core_hash(doc))
    assert len(v4_of_v3) > 1
    assert all(len(v4) == 1 for v4 in v4_of_v3.values())
    # And v4 does merge v3 cores, or the above would hold of a no-op.
    assert len({c for v4 in v4_of_v3.values() for c in v4}) < len(v4_of_v3)


# ── core rule v5: the negative side is not core ───────────────────────────

_ZEROED = {"3": make_node("ConditioningZeroOut", conditioning=["2", 0])}


def test_core_v5_groups_a_typed_negative_with_a_zeroed_one():
    """Whether the negative is typed or zeroed is the prompt's value, not the
    graph's identity; which graph has the box is a trait that picks the base."""
    typed, zeroed = make_graph(), make_graph(extra=_ZEROED)
    assert graph_key(_core_strip_v4(_doc(typed))) != graph_key(
        _core_strip_v4(_doc(zeroed))
    )
    assert core_hash(_doc(typed)) == core_hash(_doc(zeroed))
    for node_id in ("1", "2", "4", "5", "6", "7"):
        assert _core_label(typed, node_id) == _core_label(zeroed, node_id)
    assert "3" not in core_node_labels(_doc(typed))
    assert graph_traits(_doc(typed)) == (NEGATIVE_PROMPT,)
    assert graph_traits(_doc(zeroed)) == ()
    # The negative: the positive side is the graph still.
    other = make_graph(
        extra={"2": make_node("CLIPTextEncodeFlux", t5xxl="a", clip=["1", 1])}
    )
    assert core_hash(_doc(other)) != core_hash(_doc(typed))


def test_core_v5_is_a_function_of_the_v4_core():
    """Many-to-one: graphs sharing a v4 core share a v5 core (data step 15)."""
    twins = [*CORE_V3_TWINS.values(), *CORE_V4_TWINS.values(), (None, _ZEROED)]
    graphs = [
        make_graph(**variant, extra=extra)
        for variant in ({}, {"upscale": True}, {"img2img": True})
        for extra in [None, *(twin for pair in twins for twin in pair)]
    ]
    v5_of_v4: dict[str, set[str]] = {}
    for graph in graphs:
        doc = _doc(graph)
        v5_of_v4.setdefault(graph_key(_core_strip_v4(doc)), set()).add(core_hash(doc))
    assert all(len(v5) == 1 for v5 in v5_of_v4.values())
    assert len({c for v5 in v5_of_v4.values() for c in v5}) < len(v5_of_v4)


def test_the_intermediate_save_stage_is_the_same_with_loras_kept_or_stripped():
    """Review of #1822: the stage is read with LoRA loaders stripped whatever
    the grouping does with them. A loader is neither a sink nor a sampler, so
    the saves the core drops are the same either way."""
    graph = make_graph(
        loras=("a.safetensors",),
        extra={**second_pass(("5", 0), model=("L0", 0)), **FIRST_PASS_SAVE},
    )
    nodes = identity._reduce(_doc(graph))
    kept = identity._core_of(nodes, False, rule=3)[0]
    assert "L0" in kept, "the LoRA loader was stripped, so this proves nothing"
    assert (
        identity._saves_along_the_way(identity._v4_strip(kept))[0]
        == identity.intermediate_saves(nodes)
        == {"71"}
    )


def test_an_extra_lora_loader_splits_when_loras_are_not_stripped():
    plain, member = _doc(make_graph()), _doc(make_graph(loras=("a.safetensors",)))
    assert core_hash(plain, strip_loras=False) != core_hash(member, strip_loras=False)


def test_img2img_and_txt2img_do_not_stack():
    assert core_hash(_doc(make_graph())) != core_hash(_doc(make_graph(img2img=True)))


def test_a_real_step_added_does_not_stack():
    # Wired in: a loader nothing reads is a dead node, and the core prunes it.
    extra = {
        "98": make_node("ControlNetLoader", control_net_name="canny.safetensors"),
        "99": make_node(
            "ControlNetApply", conditioning=["2", 0], control_net=["98", 0]
        ),
    }
    extra["5"] = make_graph()["5"]
    extra["5"]["inputs"]["positive"] = ["99", 0]
    assert core_hash(_doc(make_graph())) != core_hash(_doc(make_graph(extra=extra)))


# ── special groups and traits ───────────────────────────────────────────────


def test_special_groups_says_what_one_graph_has():
    """The post-processing one card has, which its generated name needs (#1454).

    The empty tuple is a real answer and not a failure to look: a plain txt2img
    graph genuinely carries no post-processing, which is what lets a name claim
    the workflow is plain.
    """
    assert special_groups(_doc(make_graph())) == ()
    assert special_groups(_doc(make_graph(face_detailer=True))) == (FACE_DETAILER,)
    assert special_groups(_doc(make_graph(upscale=True))) == (UPSCALE,)
    # A hires fix is an upscale: the second sampler goes with the latent
    # upscale it refines, exactly as `core_hash` strips it.
    assert special_groups(_doc(make_graph(hires=True))) == (UPSCALE,)
    # An upscale before anything is sampled prepares the input picture.
    upscaled_input = {
        "40": make_node("UpscaleModelLoader", model_name="4x.pth"),
        "41": make_node(
            "ImageUpscaleWithModel", upscale_model=["40", 0], image=["10", 0]
        ),
        "11": make_node("ImageScale", image=["41", 0], width=512, height=512),
    }
    assert special_groups(_doc(make_graph(img2img=True, extra=upscaled_input))) == ()
    # Plumbing is not post-processing, and a LoRA is not either.
    assert special_groups(_doc(make_graph(preview=True))) == ()
    assert special_groups(_doc(make_graph(loras=("alice.safetensors",)))) == ()
    # **Declaration order, never the graph's.** The cached value is a string
    # and two derivations of one topology have to compare byte for byte, so a
    # set's iteration order would make the cache churn at random.
    both = _doc(make_graph(upscale=True, face_detailer=True))
    assert special_groups(both) == (UPSCALE, FACE_DETAILER)


def test_traits_say_what_the_core_does_that_the_type_cannot():
    """One graph per kind #1722 found told apart only by "(2)"..."(14)".

    Every graph here is txt2img with no stage, so its generated name is the
    same; the trait is the only thing that can say how they differ.
    """
    # A single pass has no pass trait. Its typed negative prompt is a trait
    # (the Klein rows differ by exactly that), and zeroing the positive is not.
    assert graph_traits(_doc(make_graph())) == (NEGATIVE_PROMPT,)
    zeroed = {"3": make_node("ConditioningZeroOut", conditioning=["2", 0])}
    assert graph_traits(_doc(make_graph(extra=zeroed))) == ()
    # A hires fix's second sampler is an upscale stage, stripped from the core
    # like the grouping strips it: not "two-pass".
    assert graph_traits(_doc(make_graph(hires=True, extra=zeroed))) == ()

    # Two chained samplers, the first's latent straight into the second.
    two_pass = second_pass(("5", 0))
    assert graph_traits(_doc(make_graph(extra={**zeroed, **two_pass}))) == (TWO_PASS,)

    # The same with a model chain of its own for the second pass.
    own_model = {
        **second_pass(("5", 0), model=("60", 0)),
        "60": make_node("CheckpointLoaderSimple", ckpt_name="refiner.safetensors"),
    }
    assert graph_traits(_doc(make_graph(extra={**zeroed, **own_model}))) == (
        TWO_PASS,
        MODEL_PER_PASS,
    )

    # The first pass's picture saved as well as the last: off the core since
    # rule v4, so not a trait.
    saved = {**two_pass, **FIRST_PASS_SAVE}
    assert graph_traits(_doc(make_graph(extra={**zeroed, **saved}))) == (TWO_PASS,)

    # Decoded, re-encoded and sampled again: an img2img refine. A likeness gate
    # in front of the save is stripped where the graph samples (rule v4).
    refine = {
        **second_pass(("81", 0)),
        "80": make_node("VAEDecode", samples=["5", 0], vae=["1", 2]),
        "81": make_node("VAEEncode", pixels=["80", 0], vae=["1", 2]),
    }
    assert graph_traits(_doc(make_graph(extra={**zeroed, **refine}))) == (REFINE,)
    assert graph_traits(_doc(make_graph(extra={**zeroed, **refine, **GATED}))) == (
        REFINE,
    )
    # With no sampler the gate is what the graph does, and the name says so.
    assert graph_traits(_doc(_gate_only(gated=True))) == (LIKENESS_GATE,)

    # A crop-and-stitch pass through pipes: the second sampler's latent comes
    # from a node that encodes inside itself, fed a crop of the first pass's
    # decode. A refine, and of ONE model, though each pass reads it by pipe.
    piped = {
        "50": make_node("ToBasicPipe", model=["1", 0], positive=["2", 0], vae=["1", 2]),
        "5": make_node(
            "ImpactKSamplerBasicPipe", basic_pipe=["50", 0], latent_image=["4", 0]
        ),
        "51": make_node("VAEDecode", samples=["5", 1], vae=["5", 2]),
        "52": make_node("InpaintCropImproved", image=["51", 0]),
        "53": make_node("FromBasicPipe", basic_pipe=["5", 0]),
        "54": make_node(
            "InpaintEasyModel", inpaint_image=["52", 1], positive=["53", 3]
        ),
        "55": make_node(
            "KSampler", model=["53", 0], positive=["54", 0], latent_image=["54", 2]
        ),
        "6": make_node("VAEDecode", samples=["55", 0], vae=["53", 2]),
        "56": make_node(
            "InpaintStitchImproved", stitcher=["52", 0], inpainted_image=["6", 0]
        ),
        "7": make_node("SaveImage", images=["56", 0], filename_prefix="out"),
    }
    assert graph_traits(_doc(make_graph(extra={**zeroed, **piped}))) == (REFINE,)

    # Reference images, counted: one edit reference is not two.
    one_ref = {
        "R1": make_node("ReferenceLatent", conditioning=["2", 0]),
        "5": make_node(
            "KSampler",
            model=["1", 0],
            positive=["R1", 0],
            negative=["3", 0],
            latent_image=["4", 0],
            seed=1,
        ),
    }
    two_refs = {**one_ref, "R2": make_node("ReferenceLatent", conditioning=["R1", 0])}
    two_refs["5"] = make_node(
        "KSampler",
        model=["1", 0],
        positive=["R2", 0],
        negative=["3", 0],
        latent_image=["4", 0],
        seed=1,
    )
    assert graph_traits(_doc(make_graph(extra={**zeroed, **one_ref}))) == (
        "references:1",
    )
    assert graph_traits(_doc(make_graph(extra={**zeroed, **two_refs}))) == (
        "references:2",
    )
    # A reference nothing samples from is not counted: an unused one, and one
    # feeding only a stage, are dead once the core strip has run, and pruned.
    unused = {**one_ref, "R9": make_node("ReferenceLatent", conditioning=["2", 0])}
    assert graph_traits(_doc(make_graph(extra={**zeroed, **unused}))) == (
        "references:1",
    )
    into_stage = {
        **unused,
        "31": make_node(
            "FaceDetailer",
            image=["6", 0],
            model=["1", 0],
            clip=["1", 1],
            vae=["1", 2],
            positive=["R9", 0],
            negative=["3", 0],
            bbox_detector=["30", 0],
        ),
    }
    assert graph_traits(
        _doc(make_graph(face_detailer=True, extra={**zeroed, **into_stage}))
    ) == ("references:1",)

    # A Flux 2 edit: each picture is a reference on both prompts, and the
    # edited one is a reference too. One picture beside it is one reference,
    # not four nodes' worth; the edited picture alone is none.
    edit = {
        "L1": make_node("LoadImage", image="a.png"),
        "L2": make_node("LoadImage", image="b.png"),
        "E1": make_node("VAEEncode", pixels=["L1", 0], vae=["1", 2]),
        "E2": make_node("VAEEncode", pixels=["L2", 0], vae=["1", 2]),
        "P1": make_node("ReferenceLatent", conditioning=["2", 0], latent=["E1", 0]),
        "P2": make_node("ReferenceLatent", conditioning=["P1", 0], latent=["E2", 0]),
        "N1": make_node("ReferenceLatent", conditioning=["3", 0], latent=["E1", 0]),
        "N2": make_node("ReferenceLatent", conditioning=["N1", 0], latent=["E2", 0]),
        "5": make_node(
            "KSampler",
            model=["1", 0],
            positive=["P2", 0],
            negative=["N2", 0],
            latent_image=["4", 0],
            seed=1,
        ),
    }
    assert graph_traits(_doc(make_graph(extra={**zeroed, **edit}))) == ("references:1",)
    alone = {
        **edit,
        "P2": make_node("ReferenceLatent", conditioning=["P1", 0], latent=["E1", 0]),
        "N2": make_node("ReferenceLatent", conditioning=["N1", 0], latent=["E1", 0]),
    }
    del alone["L2"], alone["E2"]
    assert graph_traits(_doc(make_graph(extra={**zeroed, **alone}))) == ()


def test_a_loader_on_its_own_is_not_the_graph_doing_the_thing():
    """Narrower than the strip, and deliberately so.

    `node_groups` puts a detector loader in the FACE_DETAILER group because it
    exists to remove a group whole - leaving the loader behind while removing
    the detailer it feeds would change the stack key for nothing. Printing is
    the opposite case: a `SAMLoader` with no detailer in front of it must not
    put "+ FaceDetailer" on the card's only identifying text, and an upscale
    model loaded and never applied must not claim an upscale.
    """
    for loader in (
        make_node("SAMLoader", model_name="sam_vit_b.pth"),
        make_node("UltralyticsDetectorProvider", model_name="face_yolo.pt"),
        make_node("UpscaleModelLoader", model_name="4x_ultra.pth"),
    ):
        graph = make_graph(extra={"99": loader})
        # The strip still sees it - that is the behaviour being narrowed, not
        # a bug - and the printed answer does not.
        assert loader["class_type"] in str(graph)
        assert special_groups(_doc(graph)) == ()

    # ... and the worker beside the loader is still counted, so the narrowing
    # did not simply switch the feature off.
    assert special_groups(_doc(make_graph(face_detailer=True))) == (FACE_DETAILER,)
    assert special_groups(_doc(make_graph(upscale=True))) == (UPSCALE,)


def test_special_groups_refuses_a_raw_graph_like_every_other_rule_here():
    """A raw graph names its models by value; every rule here needs the stored
    document. Reading one anyway would report no groups for a graph that has
    them."""
    with pytest.raises(WorkflowGraphError):
        special_groups(make_graph(face_detailer=True))


# ── type ────────────────────────────────────────────────────────────────────


def test_workflow_type():
    assert workflow_type(_doc(make_graph())) == "txt2img"
    assert workflow_type(_doc(make_graph(img2img=True))) == "img2img"
    inpaint = make_graph(img2img=True)
    inpaint["12"] = make_node("VAEEncodeForInpaint", pixels=["11", 0], vae=["1", 2])
    assert workflow_type(_doc(inpaint)) == "inpaint"
    outpaint = dict(
        inpaint, **{"13": make_node("ImagePadForOutpaint", image=["10", 0])}
    )
    assert workflow_type(_doc(outpaint)) == "outpaint"
    upscale = {
        "1": make_node("LoadImage", image="in.png"),
        "2": make_node("UpscaleModelLoader", model_name="4x.pth"),
        "3": make_node("ImageUpscaleWithModel", upscale_model=["2", 0], image=["1", 0]),
        "4": make_node("SaveImage", images=["3", 0], filename_prefix="out"),
    }
    assert workflow_type(_doc(upscale)) == "upscale"
    assert workflow_type(_doc({"1": make_node("SaveImage")})) is None
    # An empty latent by another name: not only the stock `Empty*Latent*`.
    named = make_graph(
        extra={"4": make_node("SDXL Quick Empty Latent (WLSH)", width=512)}
    )
    assert workflow_type(_doc(named)) == "txt2img"


def test_seedvr2_is_an_upscale():
    # SeedVR2 the only model sampled: an upscale workflow (#1939).
    alone = seedvr2_upscale()
    assert workflow_type(_doc(alone)) == "upscale"
    assert special_groups(_doc(alone)) == (UPSCALE,)
    # Beside a prompted pass: that pass's type, with upscaling.
    beside = make_graph(extra=seedvr2_upscale())
    assert workflow_type(_doc(beside)) == "txt2img"
    assert special_groups(_doc(beside)) == (UPSCALE,)
    # The SeedVR2 pack's upscaler samples inside itself; its loader is not
    # on its own evidence of upscaling.
    pack = {
        "1": make_node("LoadImage", image="in.png"),
        "2": make_node("SeedVR2LoadDiTModel", model="seedvr2_7b.safetensors"),
        "3": make_node("SeedVR2VideoUpscaler", image=["1", 0], dit=["2", 0]),
        "4": make_node("SaveImage", images=["3", 0], filename_prefix="up"),
    }
    assert workflow_type(_doc(pack)) == "upscale"
    loaded = make_graph(
        extra={"S2": make_node("SeedVR2LoadDiTModel", model="x.safetensors")}
    )
    assert special_groups(_doc(loaded)) == ()


PAIRED_API = Path(__file__).parent / "comfyui_workflows" / "paired" / "multigpu" / "api"


@pytest.mark.parametrize(
    "name, expected",
    [
        # Saved as a video: VHS_VideoCombine, SaveAnimatedWEBP, SaveWEBM.
        ("ComfyUI-WanVideoWrapper wanvideo2_2 I2V A14B GGUF", "video"),
        ("ComfyUI-WanVideoWrapper wanvideo_T2V", "video"),
        ("ltxvideo checkpointloadersimple distorch2", "video"),
        ("mochi checkpointloaderadvanced distorch2", "video"),
        # Wan 2.2 text to video: its `EmptyHunyuanLatentVideo` used to make it
        # `txt2img` by the `^Empty.*Latent` rule.
        ("wan2_2 distorch2 double_unet no_cpu", "video"),
        ("wan2_2 t2v lightx2v lora distorch2", "video"),
        # The same video latent saving ONE picture is text to image.
        ("wan2_2 t2i lightx2v lora distorch2", "txt2img"),
        ("sdxl checkpoint loader advanced", "txt2img"),
    ],
)
def test_a_graph_that_saves_a_video_is_a_video_workflow(name, expected):
    graph = json.loads((PAIRED_API / f"{name}.json").read_text("utf-8"))
    assert workflow_type(_doc(graph)) == expected


def test_a_video_from_a_start_frame_is_video_not_img2img():
    graph = make_graph(img2img=True)
    graph["7"] = make_node("SaveVideo", video=["6", 0], filename_prefix="out")
    assert workflow_type(_doc(graph)) == "video"


def test_a_lora_wired_around_keeps_the_core_hash():
    cover = make_graph(loras=("alice.safetensors",))
    member = make_graph(loras=("alice.safetensors",), preview=True)
    member["5"]["inputs"]["model"] = ["1", 0]  # the LoRA no longer reaches the sampler
    assert core_hash(_doc(cover)) == core_hash(_doc(member))


def test_every_slot_in_a_long_lora_chain_has_its_own_label():
    loras = tuple(f"style_{i}.safetensors" for i in range(12))
    labels = [s.label for s in slots(_doc(make_graph(loras=loras))) if s.is_lora]
    assert len(labels) == 12
    assert len(set(labels)) == 12


def test_a_picture_under_another_widget_name_is_not_a_model_slot():
    def custom(picture):
        return make_graph(extra={"98": make_node("CustomLoad", image_path=picture)})

    assert _key(custom("a.png")) == _key(custom("b.png"))


def test_post_processing_members_are_separate_cards_in_one_stack():
    plain = make_graph()
    for variant in ({"upscale": True}, {"hires": True}, {"preview": True}):
        member = make_graph(**variant)
        assert _key(plain) != _key(member)
        assert core_hash(_doc(plain)) == core_hash(_doc(member))


def test_a_picture_fed_encode_is_img2img_even_beside_an_empty_latent():
    graph = make_graph(img2img=True)
    graph["4"] = make_node("EmptyLatentImage", width=512, height=512, batch_size=1)
    assert workflow_type(_doc(graph)) == "img2img"


def test_a_raw_graph_is_refused_rather_than_read_as_having_no_models():
    with pytest.raises(WorkflowGraphError):
        slots(make_graph())
    with pytest.raises(WorkflowGraphError):
        core_hash(make_graph())


def test_the_pixlstash_picture_loader_and_a_noise_mask_are_picture_sources():
    graph = make_graph(img2img=True)
    graph["10"] = make_node("PixlStashPictureLoader", picture_ids="1,2")
    assert workflow_type(_doc(graph)) == "img2img"
    graph["13"] = make_node("SetLatentNoiseMask", samples=["12", 0])
    assert workflow_type(_doc(graph)) == "inpaint"


# ── the PixlStash shelf loaders (#1416) ─────────────────────────────────────


def _shelf_graph(checkpoint_id="11") -> dict:
    """The same txt2img graph, loading its checkpoint off the model shelf.

    ``PixlStashCheckpointLoader`` is shaped after ``CheckpointLoaderSimple`` --
    the same three outputs in the same order -- so only node 1 changes. It
    names its model by the shelf's row id rather than by digest, because a
    checkpoint's ``sha256`` is NULL until the background hasher has read it.
    """
    graph = make_graph()
    graph["1"] = make_node("PixlStashCheckpointLoader", checkpoint_id=checkpoint_id)
    return graph


def test_the_shelf_checkpoint_is_part_of_the_workflow():
    a, b = _shelf_graph("11"), _shelf_graph("12")
    assert structural_hash(a) != structural_hash(b)
    assert _key(a) != _key(b)
    # Same card rule as the house loader: a checkpoint swap stays one stack.
    assert core_hash(_doc(a)) == core_hash(_doc(b))


def test_the_shelf_checkpoint_is_the_graph_s_one_model_slot():
    found = slots(_doc(_shelf_graph("11")))
    assert [(s.class_type, s.widget, s.is_lora) for s in found] == [
        ("PixlStashCheckpointLoader", "checkpoint_id", False)
    ]
    assert found[0].asset.startswith("asset:")


def test_a_controlnet_off_the_shelf_is_the_same_workflow_as_the_stock_loader():
    """Open in ComfyUI and a run swap ``ControlNetLoader`` for the pack's
    loader on the same file, so a picture made either way is one workflow."""

    def graph(loader: dict) -> dict:
        return make_graph(
            extra={
                "60": loader,
                **positive_through(
                    "61",
                    make_node(
                        "ControlNetApply",
                        conditioning=["2", 0],
                        control_net=["60", 0],
                        strength=0.6,
                    ),
                ),
            }
        )

    stock = graph(make_node("ControlNetLoader", control_net_name="canny.safetensors"))
    shelf = graph(make_node("PixlStashControlNetLoader", control_net_sha256="cc" * 32))
    assert topology_hash(stock) != topology_hash(shelf)
    assert core_hash(_doc(stock)) == core_hash(_doc(shelf))


def test_an_upscaler_off_the_shelf_is_the_same_workflow_as_the_stock_loader():
    """The same for ``UpscaleModelLoader`` and the pack's upscale loader."""

    def graph(loader: dict) -> dict:
        return make_graph(upscale=True, extra={"40": loader})

    stock = graph(make_node("UpscaleModelLoader", model_name="4xNomos8kSC.pth"))
    shelf = graph(
        make_node("PixlStashUpscaleModelLoader", upscale_model_sha256="dd" * 32)
    )
    assert topology_hash(stock) != topology_hash(shelf)
    assert core_hash(_doc(stock)) == core_hash(_doc(shelf))
    # Both loaders are the upscale stage's, so switching it off drops either.
    for g in (stock, shelf):
        assert identity.node_groups(identity._reduce(_doc(g)))["40"] == UPSCALE


def test_the_second_text_encoder_of_a_pair_is_a_model_not_a_parameter():
    """``clip_sha256_2`` is the T5 or Llama beside a clip-l, on one node."""

    def graph(second: str) -> dict:
        return make_graph(
            extra={
                "60": make_node(
                    "PixlStashCLIPLoader",
                    clip_sha256="aa" * 32,
                    type="flux",
                    clip_sha256_2=second,
                )
            }
        )

    a, b = graph("bb" * 32), graph("cc" * 32)
    assert structural_hash(a) != structural_hash(b)
    assert _key(a) != _key(b)


def test_a_graph_with_no_shelf_loader_keeps_the_keys_it_had():
    """The keys of a graph on ComfyUI's own loader, measured before #1416.

    A pin rather than a comparison: there is nothing to compare against once
    the rule has changed. It guards the blast radius -- the new rules are two
    widget NAMES, so this graph, which carries neither, must key exactly as it
    did. It cannot fail for a change confined to those names, and is not
    claimed to: the tests below are what hold the new rules up.
    """
    graph = make_graph()
    assert (
        structural_hash(graph)
        == "dcfda8d6286e65d97f4a71e15a7d2ec710c600e1f521b36db857c17ac70ed5a3"
    )
    assert (
        topology_hash(graph)
        == "04b6983e6e0e88e757920f45dbc2fe2f8bf09e140bcb06e8c9d341bbaf150edd"
    )
    assert (
        _key(graph)
        == "a66cc0095a961c3944ce59f0b8e656ae667c18d765ec7c0c74f87b5e40cab2cf"
    )


def test_an_unpicked_shelf_widget_names_no_model():
    """Empty is the ordinary state, not the odd one.

    A shelf widget is empty until Browse has been clicked, and the CLIP
    loader's second encoder is empty on every SD and SDXL graph. Keeping it
    would file a junk asset row and write the digest of the empty string into
    the stored document as if a model had gone there.
    """
    empty = _shelf_graph("")
    assert slots(_doc(empty)) == []
    assert "asset:" not in json.dumps(_doc(empty))

    # The blank second encoder of an SD/SDXL pair, likewise: one asset on that
    # node, not two. (The node still HAS the widget, and a nulled widget keeps
    # its name by design, so this is about the value and not the shape.)
    def clip_loader(**widgets):
        return make_graph(
            extra={"60": make_node("PixlStashCLIPLoader", type="sdxl", **widgets)}
        )

    blank = clip_loader(clip_sha256="aa" * 32, clip_sha256_2="")
    assert {s.widget for s in slots(_doc(blank))} == {"ckpt_name", "clip_sha256"}
    # And a blank is not merely absent from the slots: it must not key the
    # graph either, or two SD/SDXL workflows differing in nothing fork.
    assert structural_hash(blank) != structural_hash(
        clip_loader(clip_sha256="aa" * 32, clip_sha256_2="bb" * 32)
    )
    assert "asset:" + _digest_of_empty() not in json.dumps(_doc(blank))


def _digest_of_empty() -> str:
    """The reference a blank widget used to be filed as."""
    return hashlib.sha256(b"").hexdigest()


def test_a_checkpoint_id_written_as_a_number_names_the_same_model():
    """A script-written prompt carries it as JSON number; the node runs it."""
    as_text, as_number = _shelf_graph("11"), _shelf_graph(11)
    assert structural_hash(as_text) == structural_hash(as_number)
    assert _key(as_text) == _key(as_number)
    # `True` is an `int` in Python and is not a shelf id.
    assert slots(_doc(_shelf_graph(True))) == []


def test_a_numbered_digest_slot_is_a_lora_slot_and_takes_a_mark():
    """`SHA256_FIELD_RE` keys it, so `is_lora_widget` has to claim it.

    Missed, it is a non-LoRA slot and reaches the card key unconditionally, so
    swapping a character LoRA in a stacker's second slot forks the workflow
    into a new card -- what marks exist to prevent.
    """

    def stacker(second: str) -> dict:
        return make_graph(
            extra={
                "60": make_node(
                    "PixlStashLoraStacker",
                    lora_sha256="aa" * 32,
                    lora_sha256_2=second,
                )
            }
        )

    a, b = stacker("bb" * 32), stacker("cc" * 32)
    assert [s.is_lora for s in slots(_doc(a)) if s.widget.startswith("lora_")] == [
        True,
        True,
    ]
    # Both are recipe slots by default, so the card does not fork on a swap.
    assert _key(a) == _key(b)
    # ...but the variant hash still moves, because the recipe did.
    assert structural_hash(a) != structural_hash(b)


def test_a_checkpoint_id_that_is_not_a_shelf_id_names_nothing():
    """The node refuses anything but digits, so the hash rule does too.

    Name-only would let any node with a widget of that name write whatever it
    holds into ``workflow_recipe_asset``, which is kept forever and shared.
    """
    for value in (
        "",
        "Not A Model",
        "a picture of a cat\nin two lines",
        # `^\d+$` accepts both of these -- `$` matches before a final newline,
        # and a character class says nothing about length. `str.isdigit()` and
        # the cap are what refuse them.
        "11\n",
        "1" * 400,
        "x" * 400,
    ):
        assert slots(_doc(_shelf_graph(value))) == [], value
    # A third-party node is judged by the same rule: digits are a model
    # whoever carries them, and anything else is a parameter.
    prose = make_graph(
        extra={"60": make_node("SomeOtherPack_Loader", checkpoint_id="latest")}
    )
    assert [s.widget for s in slots(_doc(prose))] == ["ckpt_name"]
