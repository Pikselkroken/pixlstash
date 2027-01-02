"""Detection of a workflow's inputs and outputs (#1302), import as-is (#1303),
and the watched workflows folder (#1304)."""

import copy
import importlib.util
import json
import logging
import sqlite3
import os
import pathlib
import shutil
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import send2trash as send2trash_package
from fastapi import HTTPException

import pixlstash.routes.comfyui as comfyui_module
import pixlstash.routes.workflows as workflows_module
import pixlstash.server as server_module
from pixlstash.hub.db import HubDatabase
from pixlstash.hub import workflow_origin
from pixlstash.hub.workflow_card_reads import Workflow, manual_document
from pixlstash.hub.workflow_group_writes import (
    create_manual_workflow,
    set_group_hidden,
    set_manual_api_document,
)
from pixlstash.services import workflow_bindings, workflow_inbox
from pixlstash.services import workflow_run_service as run_service
from pixlstash.services.workflow_inputs import (
    FIXED,
    PICKER,
    SELECTION,
    CardInput,
    node_title,
    resolve_fills,
    resolve_input_modes,
)
from pixlstash.services.prompt_assist import assemble
from pixlstash.services.workflow_hash import (
    WorkflowGraphError,
    reduce_ui_graph,
    structural_hash,
    topology_hash,
)
from pixlstash.services.workflow_bindings import run_targets
from pixlstash.services.workflow_io import (
    api_graph,
    detect_workflow_io,
    with_converted_graph,
)
from pixlstash.utils.comfyui_utilities import (
    PROMPT_ASSIST_META,
    NotAWorkflowError,
    blank_picture_inputs,
    check_comfy_workflow,
    extract_generation_info,
    is_api_format,
    is_comfy_workflow,
    loaded_model_widgets,
    rewritten_prompt_input,
)
from pixlstash.utils.workflow_ids import WORKFLOW_TAG_KEY, stamp_workflow_id
from tests.utils import named_pipe

BUILT_IN = (
    pathlib.Path(comfyui_module.__file__).parent.parent
    / "data"
    / "comfyui-workflows"
    / "built-in"
)
UI_FIXTURES = pathlib.Path(__file__).parent / "comfyui_workflows"
TEMPLATES = BUILT_IN.parents[1] / "workflow_templates"


def _load(path: pathlib.Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _node(class_type: str, **inputs) -> dict:
    return {"class_type": class_type, "inputs": inputs}


def _t2i_graph() -> dict:
    return {
        "1": _node("CheckpointLoaderSimple", ckpt_name="model.safetensors"),
        "2": _node("CLIPTextEncode", text="a cat", clip=["1", 1]),
        "3": _node("CLIPTextEncode", text="blurry", clip=["1", 1]),
        "4": _node(
            "KSampler", model=["1", 0], positive=["2", 0], negative=["3", 0], seed=1
        ),
        "5": _node("VAEDecode", samples=["4", 0], vae=["1", 2]),
        "6": _node("SaveImage", images=["5", 0], filename_prefix="x"),
    }


@pytest.mark.parametrize(
    "name, expected",
    [
        ("FLUX.2 Klein 9B Edit.json", (("9",), ("76",), ("75:74",), ())),
        ("FLUX.2 Klein 9B T2I.json", (("9",), (), ("75:74",), ("75:67",))),
        # The negative is ConditioningZeroOut of the positive: no prompt.
        ("FLUX.2 Klein 9B Inpaint.json", (("16",), ("1",), ("9",), ())),
        ("MiniMax H3 Image Inpaint (PixlStash).json", (("11",), ("1",), ("6",), ())),
        ("Qwen-Image 2.1 Inpaint.json", (("16",), ("1",), ("9",), ())),
        ("Qwen-Image-Edit 2511 Inpaint.json", (("16",), ("1",), ("9",), ())),
        ("MiniMax H3 Image T2I (PixlStash).json", (("11",), (), ("22", "6"), ())),
        # The character sheet workflows (#2700); a zeroed negative again.
        ("FLUX.2 Klein 9B Sheet.json", (("18",), (), ("6",), ())),
        ("FLUX.2 Klein 9B Sheet from Reference.json", (("18",), ("1",), ("6",), ())),
        (
            "MiniMax H3 Image Sheet from Reference (PixlStash).json",
            (("11",), ("1",), ("6",), ()),
        ),
        ("Qwen-Image 2.1 Sheet.json", (("18",), (), ("9",), ())),
        ("Qwen-Image 2.1 Sheet from Reference.json", (("18",), ("1",), ("9",), ())),
    ],
)
def test_built_in_api_workflows(name, expected):
    found = detect_workflow_io(_load(BUILT_IN / name))
    assert (
        found.save_nodes,
        found.picture_inputs,
        found.positive_prompts,
        found.negative_prompts,
    ) == expected
    assert found.ambiguities == ()


@pytest.mark.parametrize(
    "name, positive, negative",
    [
        # Sampler, guider and encoders all live inside subgraph definitions.
        ("image_flux2_klein_t2i.json", ("75:74",), ("75:67",)),
        ("image_z_image.json", ("76:67",), ("76:71",)),
        # Negative runs through ConditioningZeroOut: no negative prompt.
        ("image_z_image_turbo.json", ("57:27",), ()),
        # Two KSamplerAdvanced on the same prompts are not ambiguous.
        ("video_wan2_2_14B_t2v.json", ("89",), ("72",)),
    ],
)
def test_ui_workflows_through_subgraphs(name, positive, negative):
    found = detect_workflow_io(_load(UI_FIXTURES / name))
    assert found.save_nodes == (("80",) if name.startswith("video_") else ("9",))
    assert found.positive_prompts == positive
    assert found.negative_prompts == negative
    assert found.ambiguities == ()


def test_a_video_save_is_a_save_node():
    found = detect_workflow_io(_load(UI_FIXTURES / "video_wan2_2_14B_t2v.json"))
    assert found.save_nodes == ("80",)
    assert found.valid


def test_a_template_that_ends_in_the_advanced_saver_saves_a_picture():
    """ComfyUI's own templates moved from ``SaveImage`` to it, and each was
    refused as a graph that saves nothing. Every one of its savers counts, also
    beside a ``SaveImage`` (one template has both)."""
    seen = 0
    for path in sorted(TEMPLATES.glob("*.json")):
        document = _load(path)
        savers = {
            str(node["id"])
            for node in document.get("nodes") or []
            if node.get("type") == "SaveImageAdvanced" and node.get("mode", 0) == 0
        }
        if not savers:
            continue
        seen += 1
        found = detect_workflow_io(document)
        assert found.valid, path.name
        assert savers <= set(found.save_nodes), path.name
    assert seen


def test_two_save_nodes_are_reported():
    graph = _t2i_graph()
    graph["7"] = _node("SaveImage", images=["5", 0])
    found = detect_workflow_io(graph)
    assert found.save_nodes == ("6", "7")
    assert found.ambiguities == ("2 save nodes: 6, 7",)


def test_websocket_save_is_not_collected_so_not_valid():
    graph = _t2i_graph()
    graph["6"]["class_type"] = "SaveImageWebsocket"
    assert not detect_workflow_io(graph).valid


def test_prompt_envelope_and_custom_loader():
    graph = _t2i_graph()
    graph["7"] = _node("LoadImageFromPath", image="{{image_path}}")
    found = detect_workflow_io({"prompt": graph, "pixlstash_output_nodes": ["6"]})
    assert (found.save_nodes, found.picture_inputs) == (("6",), ("7",))
    assert found.positive_prompts == ("2",)


@pytest.mark.parametrize(
    "loader", ["PixlStashPictureLoader", "easy loadImageBase64", "Image Load"]
)
def test_loaders_the_name_rule_used_to_miss(loader):
    graph = _t2i_graph()
    graph["7"] = _node(loader, image="{{image_path}}")
    assert detect_workflow_io(graph).workflow_type == "i2i"


def test_an_explicit_output_choice_is_the_save_node():
    # Output collection honours pixlstash_output_nodes whatever the class.
    graph = _t2i_graph()
    graph["6"]["class_type"] = "PreviewImage"
    assert not detect_workflow_io(graph).valid
    graph["pixlstash_output_nodes"] = ["6"]
    found = detect_workflow_io(graph)
    assert found.save_nodes == ("6",)
    assert found.valid


def test_detection_never_writes_the_document():
    graph = _t2i_graph()
    before = json.dumps(graph, sort_keys=True)
    detect_workflow_io(graph)
    assert json.dumps(graph, sort_keys=True) == before


def test_two_image_loaders_are_reported_not_chosen():
    graph = _t2i_graph()
    graph["7"] = _node("LoadImage", image="a.png")
    graph["8"] = _node("LoadImage", image="b.png")
    found = detect_workflow_io(graph)
    assert found.picture_inputs == ("7", "8")
    assert found.workflow_type == "i2i"
    assert found.ambiguities == ("2 picture inputs: 7, 8",)


def test_samplers_reading_different_prompts_leave_prompts_empty():
    graph = _t2i_graph()
    graph["7"] = _node("CLIPTextEncode", text="a dog", clip=["1", 1])
    graph["8"] = _node(
        "KSampler", model=["1", 0], positive=["7", 0], negative=["3", 0], seed=1
    )
    found = detect_workflow_io(graph)
    assert found.positive_prompts == ()
    assert found.negative_prompts == ()
    assert found.ambiguities == ("2 samplers read different prompts: 4, 8",)


def test_controlnet_sides_are_followed_by_output_slot():
    graph = _t2i_graph()
    graph["7"] = _node("ControlNetApplyAdvanced", positive=["2", 0], negative=["3", 0])
    graph["4"]["inputs"].update(positive=["7", 0], negative=["7", 1])
    found = detect_workflow_io(graph)
    assert (found.positive_prompts, found.negative_prompts) == (("2",), ("3",))
    assert found.ambiguities == ()


def test_a_pack_sampler_emitting_conditioning_is_not_read_by_slot():
    # KSampler (Efficient) emits CONDITIONING+ on slot 1 and CONDITIONING- on
    # 2; read as a ControlNet, slot 1 would name the negative encoder.
    graph = _t2i_graph()
    graph["7"] = _node(
        "KSampler (Efficient)", model=["1", 0], positive=["2", 0], negative=["3", 0]
    )
    graph["4"]["inputs"].update(positive=["7", 1], negative=["7", 2])
    found = detect_workflow_io(graph)
    assert (found.positive_prompts, found.negative_prompts) == ((), ())
    assert found.ambiguities == (
        "positive prompt not found",
        "negative prompt not found",
    )


def test_a_positive_only_passthrough_is_followed():
    graph = _t2i_graph()
    graph["7"] = _node("HunyuanImageToVideo", positive=["2", 0], vae=["1", 2])
    graph["4"]["inputs"]["positive"] = ["7", 0]
    found = detect_workflow_io(graph)
    assert found.positive_prompts == ("2",)
    assert found.ambiguities == ()


def test_a_dead_end_is_not_found_rather_than_no_prompt():
    graph = _t2i_graph()
    graph["7"] = _node("ConditioningFromNowhere", strength=1.0)
    graph["4"]["inputs"]["positive"] = ["7", 0]
    found = detect_workflow_io(graph)
    assert (found.positive_prompts, found.negative_prompts) == ((), ("3",))
    assert found.ambiguities == ("positive prompt not found",)


def _i2v_graph() -> dict:
    """MiniMax H3's shape: one node takes clip and text and makes the conditioning."""
    return {
        "1": _node("CLIPLoader", clip_name="clip.safetensors"),
        "2": _node("LoadImage", image="a.png"),
        "3": _node(
            "MiniMaxH3ImageToVideo", prompt="a cat", clip=["1", 0], first_frame=["2", 0]
        ),
        "4": _node("BasicGuider", conditioning=["3", 0]),
        "5": _node("SamplerCustomAdvanced", guider=["4", 0], latent_image=["3", 1]),
        "6": _node("SaveImage", images=["5", 0]),
    }


def test_a_node_taking_clip_and_no_conditioning_is_the_prompt_node():
    """Whatever its class is called (#1832)."""
    found = detect_workflow_io(_i2v_graph())
    assert (found.positive_prompts, found.ambiguities) == (("3",), ())
    assert run_targets(_i2v_graph())["caption"] == [
        {"path": ["3", "inputs", "prompt"], "template": None}
    ]


def test_a_node_taking_clip_and_conditioning_is_walked_through():
    """`GLIGENTextBoxApply` adds a box to a prompt; it is not the prompt."""
    graph = _t2i_graph()
    graph["7"] = _node(
        "GLIGENTextBoxApply", text="a hat", clip=["1", 1], conditioning_to=["2", 0]
    )
    graph["4"]["inputs"]["positive"] = ["7", 0]
    assert detect_workflow_io(graph).positive_prompts == ("2",)


def test_conditioning_nodes_taking_prompts_are_not_samplers():
    # The ControlNet reads only encoder 2 while the sampler reads 2 and 9;
    # counted as a sampler it would turn this into a disagreement.
    graph = _t2i_graph()
    graph["7"] = _node("ControlNetApplyAdvanced", positive=["2", 0], negative=["3", 0])
    graph["9"] = _node("CLIPTextEncode", text="a hat", clip=["1", 1])
    graph["10"] = _node(
        "ConditioningCombine", conditioning_1=["7", 0], conditioning_2=["9", 0]
    )
    graph["4"]["inputs"].update(positive=["10", 0], negative=["7", 1])
    found = detect_workflow_io(graph)
    assert (found.positive_prompts, found.negative_prompts) == (("2", "9"), ("3",))
    assert found.ambiguities == ("2 positive prompts: 2, 9",)


def test_basic_guider_conditioning_is_the_positive_prompt():
    graph = {
        "1": _node("CLIPTextEncode", text="a cat"),
        "2": _node("FluxGuidance", conditioning=["1", 0], guidance=3.5),
        "3": _node("BasicGuider", conditioning=["2", 0]),
        "4": _node("SamplerCustomAdvanced", guider=["3", 0]),
        "5": _node("SaveImage", images=["4", 0]),
    }
    found = detect_workflow_io(graph)
    assert (found.positive_prompts, found.negative_prompts) == (("1",), ())


@pytest.mark.parametrize(
    "class_type, extra, positive_slot, negative_slot",
    [
        ("LTXVReferenceAudio", {"model": ["1", 0]}, 1, 2),
        ("WanInfiniteTalkToVideo", {"model": ["1", 0]}, 1, 2),
        ("WanPhantomSubjectToVideo", {}, 0, 1),
        ("WanPhantomSubjectToVideo", {}, 0, 2),
    ],
)
def test_a_conditioning_node_with_an_output_order_of_its_own_is_followed(
    class_type, extra, positive_slot, negative_slot
):
    graph = _t2i_graph()
    graph["7"] = _node(class_type, positive=["2", 0], negative=["3", 0], **extra)
    graph["4"]["inputs"].update(
        positive=["7", positive_slot], negative=["7", negative_slot]
    )
    found = detect_workflow_io(graph)
    assert (found.positive_prompts, found.negative_prompts) == (("2",), ("3",))
    assert found.ambiguities == ()


def test_the_dual_guider_reads_its_first_two_conditionings():
    # HiDream E1.1's shape: "negative" holds the positive text again, so a
    # negative written there would overwrite the prompt.
    graph = _t2i_graph()
    # The guider takes one side of it: no sampler of its own, with no negative.
    graph["7"] = _node("ControlNetApplyAdvanced", positive=["2", 0], negative=["9", 0])
    graph["9"] = _node("ConditioningZeroOut", conditioning=["2", 0])
    graph["8"] = _node(
        "DualCFGGuider",
        model=["1", 0],
        cond1=["7", 0],
        cond2=["3", 0],
        negative=["2", 0],
    )
    graph["4"] = _node("SamplerCustomAdvanced", guider=["8", 0])
    found = detect_workflow_io(graph)
    assert (found.positive_prompts, found.negative_prompts) == (("2",), ("3",))
    assert found.ambiguities == ()


def _switched_graph(other: dict, switch: str = "ComfySwitchNode") -> dict:
    """The sampler's positive is a switch between the prompt and node "8"."""
    graph = _t2i_graph()
    graph["7"] = _node(switch, switch=False, on_false=["2", 0], on_true=["8", 0])
    graph["8"] = other
    graph["4"]["inputs"]["positive"] = ["7", 0]
    return graph


@pytest.mark.parametrize("switch", ["ComfySwitchNode", "ComfySoftSwitchNode"])
def test_a_switch_between_conditionings_of_one_prompt_is_followed(switch):
    # HiDream O1's shape: the switch adds reference pictures to the prompt.
    graph = _switched_graph(
        _node("HiDreamO1ReferenceImages", positive=["2", 0], negative=["3", 0]),
        switch,
    )
    found = detect_workflow_io(graph)
    assert found.positive_prompt_nodes == ("2",)
    assert found.negative_prompts == ("3",)
    assert found.ambiguities == ()


def test_a_switch_between_two_prompts_picks_neither():
    graph = _switched_graph(_node("CLIPTextEncode", text="a dog", clip=["1", 1]))
    found = detect_workflow_io(graph)
    assert found.positive_prompt_nodes == ()
    assert found.ambiguities == ("2 positive prompts: 2, 8",)
    # Only one side runs, so a typed prompt goes to both and always arrives.
    run_service.apply_prompts(graph, "a bird", None)
    assert [graph[key]["inputs"]["text"] for key in ("2", "8")] == ["a bird"] * 2


@pytest.mark.parametrize("second, one", [("blurry", True), ("crowded", False)])
def test_stages_whose_encoder_makes_both_sides_compare_its_negative_too(second, one):
    graph = _t2i_graph()
    graph["4"]["inputs"]["negative"] = ["2", 1]
    del graph["3"]
    graph["8"] = _node(
        "KSampler", model=["1", 0], positive=["7", 0], negative=["7", 1], seed=1
    )
    for key, negative in (("2", "blurry"), ("7", second)):
        graph[key] = _node(
            "TextEncodeQwenImage21",
            prompt="a cat",
            negative_prompt=negative,
            clip=["1", 1],
        )
    found = detect_workflow_io(graph)
    if one:
        assert found.positive_prompt_nodes == ("2", "7")
        assert found.negative_prompts == ("2", "7")
        assert found.ambiguities == ()
    else:
        assert (found.positive_prompts, found.negative_prompts) == ((), ())
        assert found.ambiguities == ("2 samplers read different prompts: 4, 8",)


@pytest.mark.parametrize("linked", [False, True])
def test_two_stages_that_hold_the_same_prompt_are_one_and_both_are_written(linked):
    # SDXL's base and refiner: each has an encoder for its own text model.
    graph = _t2i_graph()
    graph["9"] = _node("PrimitiveStringMultiline", value="a cat")
    text = ["9", 0] if linked else "a cat"
    graph["2"]["inputs"]["text"] = text
    graph["7"] = _node("CLIPTextEncode", text=text, clip=["1", 1])
    graph["8"] = _node(
        "KSampler", model=["1", 0], positive=["7", 0], negative=["3", 0], seed=1
    )
    found = detect_workflow_io(graph)
    assert found.positive_prompt_nodes == ("2", "7")
    assert found.negative_prompts == ("3",)
    assert found.ambiguities == ()

    report = run_service.apply_prompts(graph, "a dog", None)
    assert (report["positive_text"], report["unplaced"]) == ("a cat", [])
    assert [graph[key]["inputs"]["text"] for key in ("2", "7")] == ["a dog", "a dog"]


@pytest.mark.parametrize(
    "class_type, inputs",
    [
        ("LotusConditioning", {}),
        ("SVD_img2vid_Conditioning", {"init_image": ["5", 0], "vae": ["1", 2]}),
        # Its input's name says conditioning, and a latent is behind it.
        ("SeedVR2Conditioning", {"model": ["1", 0], "vae_conditioning": ["10", 0]}),
    ],
)
def test_a_sampler_that_reads_no_words_does_not_hide_the_prompt(class_type, inputs):
    # A depth map made in the same graph, or the picture upscaled or animated.
    graph = _t2i_graph()
    graph["7"] = _node(class_type, **inputs)
    graph["10"] = _node("VAEEncode", pixels=["5", 0], vae=["1", 2])
    graph["8"] = _node("BasicGuider", model=["1", 0], conditioning=["7", 0])
    graph["9"] = _node("SamplerCustomAdvanced", guider=["8", 0])
    found = detect_workflow_io(graph)
    assert (found.positive_prompts, found.negative_prompts) == (("2",), ("3",))
    assert found.ambiguities == ()

    # Without the other sampler there is no prompt, and nothing was missed.
    del graph["4"]
    found = detect_workflow_io(graph)
    assert (found.positive_prompts, found.ambiguities) == ((), ())


def test_list_route_classifies_by_detection(tmp_path, monkeypatch, caplog):
    t2i = _t2i_graph()
    i2i = _t2i_graph()
    i2i["7"] = _node("LoadImage", image="a.png")
    no_save = _t2i_graph()
    del no_save["6"]
    for name, graph in (("t2i", t2i), ("i2i", i2i), ("nosave", no_save)):
        (tmp_path / f"{name}.json").write_text(json.dumps(graph), encoding="utf-8")
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    # Detection raises on this, but the placeholder scan it carries still holds.
    (tmp_path / "nograph.json").write_text(
        json.dumps({"note": "{{image_path}} {{caption}}"}), encoding="utf-8"
    )
    monkeypatch.setattr(comfyui_module, "_workflow_dirs", lambda: [("user", tmp_path)])

    router = comfyui_module.create_router(MagicMock())
    endpoint = next(
        route.endpoint
        for route in router.routes
        if getattr(route, "path", None) == "/comfyui/workflows"
        and "GET" in route.methods
    )
    comfyui_module._describe_workflow.cache_clear()
    workflows = endpoint()["workflows"]
    listed = {
        item["name"]: (item["valid"], item["workflow_type"]) for item in workflows
    }
    missing = {item["name"]: item["missing_placeholders"] for item in workflows}
    # A token is no longer a target: only a binding or detection is.
    assert len(missing["nograph.json"]) == 2
    assert len(missing["broken.json"]) == 2
    assert missing["i2i.json"] == []
    assert missing["t2i.json"] == ["{{image_path}}"]
    # None of these carry a placeholder, so placeholder detection would have
    # called every one of them an invalid t2i.
    assert listed == {
        "t2i.json": (True, "t2i"),
        "i2i.json": (True, "i2i"),
        "nosave.json": (False, "t2i"),
        "broken.json": (False, "t2i"),
        "nograph.json": (False, "t2i"),
    }
    # A second listing reuses the descriptions: a broken file is logged once.
    caplog.clear()
    assert endpoint()["workflows"] == workflows
    assert "broken.json" not in caplog.text
    (tmp_path / "broken.json").write_text(json.dumps(t2i), encoding="utf-8")
    relisted = {item["name"]: item["valid"] for item in endpoint()["workflows"]}
    assert relisted["broken.json"] is True


def _route(router, path, method="POST"):
    return next(
        route.endpoint
        for route in router.routes
        if getattr(route, "path", None) == path and method in route.methods
    )


def _request(client_id=None):
    """The one thing a handler called directly reads off the request.

    ``OriginClientMiddleware`` puts the originating tab's ``X-Client-Id`` on
    ``request.state``, and the import route threads it into the
    ``CHANGED_WORKFLOWS`` event so that tab can recognise its own change
    (v1.12 B4). Calling the endpoint as a function skips the middleware, so
    the state it would have set is supplied here.
    """
    return SimpleNamespace(state=SimpleNamespace(origin_client_id=client_id))


def _fill_run_inputs(workflow, image, caption):
    """What the retired run routes did with a graph's bindings (#1410).

    ``routes/comfyui._fill_run_inputs`` was deleted with ``run_i2i``/``run_t2i``;
    the behaviour under test here was always ``workflow_bindings``', so this is
    the two calls it wrapped and nothing else. A binding that does not resolve
    raises ``BindingError`` rather than the route's 400.
    """
    instance = copy.deepcopy(workflow)
    workflow_bindings.fill(
        instance,
        workflow_bindings.run_targets(workflow),
        {
            workflow_bindings.IMAGE: image,
            workflow_bindings.CAPTION: caption or None,
        },
    )
    return instance


def test_migration_binds_tokens_and_restores_neutral_values():
    graph = _t2i_graph()
    graph["2"]["inputs"]["text"] = "{{caption}}"
    graph["3"]["inputs"]["text"] = "photo of {{caption}}, sharp"
    graph["7"] = _node("LoadImage", image="{{image_path}}")
    # A title is not an input, whatever it says.
    graph["7"]["_meta"] = {"title": "{{image_path}} loader"}
    original = json.dumps(graph, sort_keys=True)

    migrated, changed = workflow_bindings.migrate_placeholders(graph)

    assert changed
    assert json.dumps(graph, sort_keys=True) == original
    assert migrated["7"]["_meta"] == {"title": "{{image_path}} loader"}
    del migrated["7"]["_meta"]
    body = {k: v for k, v in migrated.items() if k != workflow_bindings.BINDINGS_KEY}
    assert "{{" not in json.dumps(body)
    migrated["7"]["_meta"] = {"title": "{{image_path}} loader"}
    assert migrated["2"]["inputs"]["text"] == ""
    assert migrated["7"]["inputs"]["image"] == "example.png"
    assert migrated["3"]["inputs"]["text"] == "photo of , sharp"
    bindings = {
        (b["role"], b["node"], tuple(b["path"]), b["recovered"])
        for b in migrated[workflow_bindings.BINDINGS_KEY]
    }
    assert bindings == {
        ("caption", "2", ("2", "inputs", "text"), True),
        ("caption", "3", ("3", "inputs", "text"), False),
        ("image", "7", ("7", "inputs", "image"), True),
    }
    # The embedded token keeps its string as a template, and a run fills it
    # the way the old substitution did.
    (template,) = [
        b for b in migrated[workflow_bindings.BINDINGS_KEY] if not b["recovered"]
    ]
    assert template["template"] == "photo of {{caption}}, sharp"
    filled = _fill_run_inputs(migrated, "up.png", "a cat")
    assert filled["3"]["inputs"]["text"] == "photo of a cat, sharp"
    assert filled["2"]["inputs"]["text"] == "a cat"
    assert filled["7"]["inputs"]["image"] == "up.png"
    # What the string said before it became a template is gone: flagged.
    assert workflow_bindings.is_flagged(migrated)
    # Nothing left to migrate.
    assert workflow_bindings.migrate_placeholders(migrated) == (migrated, False)


def test_migration_names_the_node_in_ui_and_envelope_formats():
    ui = {
        "nodes": [
            {"id": 12, "type": "LoadImage", "widgets_values": ["{{image_path}}"]}
        ],
        "links": [],
    }
    migrated, _ = workflow_bindings.migrate_placeholders(ui)
    (binding,) = migrated[workflow_bindings.BINDINGS_KEY]
    assert (binding["node"], binding["path"]) == (
        "12",
        ["nodes", 0, "widgets_values", 0],
    )
    assert not workflow_bindings.is_flagged(migrated)

    envelope = {"prompt": {"5": _node("CLIPTextEncode", text="{{caption}}")}}
    migrated, _ = workflow_bindings.migrate_placeholders(envelope)
    (binding,) = migrated[workflow_bindings.BINDINGS_KEY]
    assert binding["node"] == "5"
    assert migrated["prompt"]["5"]["inputs"]["text"] == ""


def test_folder_migration_runs_once_backs_up_and_skips_unreadable_files(
    tmp_path, caplog
):
    graph = _t2i_graph()
    graph["7"] = _node("LoadImage", image="{{image_path}}")
    (tmp_path / "tokened.json").write_text(json.dumps(graph), encoding="utf-8")
    # The old dialog's "None (text-to-image)" with a fixed reference loader:
    # no token, and detection would otherwise start filling that loader.
    legacy = _t2i_graph()
    legacy["7"] = _node("LoadImage", image="pose.png")
    (tmp_path / "legacy.json").write_text(json.dumps(legacy), encoding="utf-8")
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    (tmp_path / "deep.json").write_text("[" * 100000 + "]" * 100000, encoding="utf-8")

    assert workflow_bindings.migrate_workflow_folder(str(tmp_path)) == 2
    assert "broken.json" in caplog.text and "deep.json" in caplog.text
    stored = _load(tmp_path / "tokened.json")
    assert stored[workflow_bindings.BINDINGS_KEY][0]["path"] == ["7", "inputs", "image"]
    assert _load(tmp_path / "tokened.json.pre-bindings") == graph
    assert _load(tmp_path / "legacy.json")[workflow_bindings.BINDINGS_KEY] == []
    assert comfyui_module._missing_placeholders(_load(tmp_path / "legacy.json")) == [
        "{{image_path}}",
        "{{caption}}",
    ]
    # A broken file cannot run either way, so it is not queued for a retry.
    assert _load(tmp_path / workflow_bindings.MIGRATION_MARKER) == {"retry": []}
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".migrating")]

    # A workflow imported as-is after the pass keeps detection.
    (tmp_path / "later.json").write_text(json.dumps(legacy), encoding="utf-8")
    assert workflow_bindings.migrate_workflow_folder(str(tmp_path)) == 0
    assert workflow_bindings.BINDINGS_KEY not in _load(tmp_path / "later.json")


def test_a_fresh_install_takes_the_marker_so_an_as_is_import_keeps_detection(
    tmp_path, monkeypatch
):
    # Start-up on a machine with no workflow folder yet, then an as-is import,
    # then a restart: the import must not be given empty bindings.
    user_dir = tmp_path / "user"
    assert workflow_bindings.migrate_workflow_folder(str(user_dir)) == 0
    assert (user_dir / workflow_bindings.MIGRATION_MARKER).exists()

    monkeypatch.setattr(comfyui_module, "workflow_user_dir", lambda: str(user_dir))
    monkeypatch.setattr(
        comfyui_module, "_workflow_dirs", lambda: [("user", str(user_dir))]
    )
    hub = HubDatabase(str(tmp_path / "hub.db"))
    try:
        server = MagicMock(hub=hub)
        server.vault.library_uuid = None
        endpoint = _route(
            comfyui_module.create_router(server), "/comfyui/workflows/import"
        )
        graph = _t2i_graph()
        graph["7"] = _node("LoadImage", image="a.png")
        body = endpoint(_request(), {"name": "mine", "workflow": graph})

        assert workflow_bindings.migrate_workflow_folder(str(user_dir)) == 0
        stored = manual_document(hub, body["workflow_id"])
        assert stored == graph
        assert comfyui_module._missing_placeholders(stored) == []
    finally:
        hub.close()


def test_a_file_that_could_not_be_written_is_retried_and_nothing_else(
    tmp_path, monkeypatch
):
    graph = _t2i_graph()
    graph["2"]["inputs"]["text"] = "{{caption}}"
    (tmp_path / "locked.json").write_text(json.dumps(graph), encoding="utf-8")
    (tmp_path / "fine.json").write_text(json.dumps(graph), encoding="utf-8")
    real_replace = workflow_bindings.os.replace

    def locked_replace(src, dst):
        if dst.endswith("locked.json"):
            raise PermissionError("held by another program")
        return real_replace(src, dst)

    monkeypatch.setattr(workflow_bindings.os, "replace", locked_replace)
    assert workflow_bindings.migrate_workflow_folder(str(tmp_path)) == 1
    assert _load(tmp_path / workflow_bindings.MIGRATION_MARKER) == {
        "retry": ["locked.json"]
    }
    assert "{{caption}}" in (tmp_path / "locked.json").read_text(encoding="utf-8")
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".migrating")]

    # Next start: only the stranded file is tried, and an as-is import made in
    # between is left alone.
    monkeypatch.setattr(workflow_bindings.os, "replace", real_replace)
    (tmp_path / "new.json").write_text(json.dumps(_t2i_graph()), encoding="utf-8")
    assert workflow_bindings.migrate_workflow_folder(str(tmp_path)) == 1
    assert workflow_bindings.BINDINGS_KEY in _load(tmp_path / "locked.json")
    assert workflow_bindings.BINDINGS_KEY not in _load(tmp_path / "new.json")
    assert _load(tmp_path / workflow_bindings.MIGRATION_MARKER) == {"retry": []}


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_the_migration_does_not_read_a_named_pipe(tmp_path):
    """Opening a named pipe to read waits for a writer, which would hold
    start-up for good."""
    graph = _t2i_graph()
    graph["2"]["inputs"]["text"] = "{{caption}}"
    (tmp_path / "fine.json").write_text(json.dumps(graph), encoding="utf-8")

    with named_pipe(str(tmp_path / "pipe.json")) as freed:
        rewritten = workflow_bindings.migrate_workflow_folder(str(tmp_path))

    assert freed == [], "the migration opened the named pipe"
    assert rewritten == 1


def test_server_start_up_runs_the_migration_on_the_user_folder(tmp_path, monkeypatch):
    # The suite turns the migration off (conftest) because the real folder is
    # machine-global. Here it is a tmp folder, so the wiring itself is checked.
    user_dir = tmp_path / "workflows"
    user_dir.mkdir()
    graph = _t2i_graph()
    graph["2"]["inputs"]["text"] = "{{caption}}"
    (user_dir / "old.json").write_text(json.dumps(graph), encoding="utf-8")
    monkeypatch.setattr(server_module, "workflow_user_dir", lambda: str(user_dir))
    monkeypatch.setattr(server_module.Server, "DEFAULT_MIGRATE_WORKFLOW_TOKENS", True)
    # The inbox is reconciled after the migration and watched from start-up.
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "dropped.json").write_text(json.dumps(_t2i_graph()), encoding="utf-8")
    monkeypatch.setattr(server_module, "workflow_inbox_dir", lambda: str(inbox))
    monkeypatch.setattr(comfyui_module, "workflow_user_dir", lambda: str(user_dir))
    # Every built-in is listed on the Workflows page at start-up.
    builtin = tmp_path / "built-in"
    builtin.mkdir()
    shipped = _t2i_graph()
    shipped["2"]["inputs"]["text"] = "a dog"
    (builtin / "Shipped.json").write_text(json.dumps(shipped), encoding="utf-8")
    monkeypatch.setattr(comfyui_module, "WORKFLOW_BUILTIN_DIR", str(builtin))
    monkeypatch.setattr(
        comfyui_module,
        "_workflow_dirs",
        lambda: [("user", str(user_dir)), ("built-in", str(builtin))],
    )
    monkeypatch.setattr(server_module.Server, "DEFAULT_WATCH_WORKFLOW_INBOX", True)
    monkeypatch.setattr(server_module.Server, "DEFAULT_LIST_BUILTIN_WORKFLOWS", True)
    config_path = tmp_path / "config" / "server-config.json"
    config_path.parent.mkdir()
    config_path.write_text(json.dumps({"port": 8000}), encoding="utf-8")

    server = server_module.Server(str(config_path))
    try:
        assert workflow_bindings.BINDINGS_KEY in _load(user_dir / "old.json")
        assert (user_dir / workflow_bindings.MIGRATION_MARKER).exists()
        # The dropped file, and the built-in listed on the Workflows page.
        stored = server.hub.fetchall("SELECT document FROM workflow_document")
        documents = sorted((json.loads(row["document"]) for row in stored), key=str)
        assert documents == sorted([_t2i_graph(), shipped], key=str)
        assert server._workflow_inbox_watcher is not None
    finally:
        server.__exit__(None, None, None)


def test_the_e2e_launcher_moves_the_workflow_folders_under_its_work_dir():
    # The other half of the next test: the launcher must ask for the move.
    path = pathlib.Path(__file__).parents[1] / "frontend/e2e/serve_e2e_backend.py"
    spec = importlib.util.spec_from_file_location("serve_e2e_backend", path)
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    overrides = launcher.server_overrides(launcher.WORK_DIR / "images")
    assert overrides["enable_test_hooks"] is True
    data = pathlib.Path(overrides["e2e_data_dir"])
    assert data.is_relative_to(launcher.WORK_DIR) and data != launcher.WORK_DIR


def test_e2e_data_dir_moves_the_workflow_folders_and_the_trash(tmp_path, monkeypatch):
    # The server moves both for the whole process; undone at teardown. The
    # data directory and the trash it moves away from are stand-ins, so a
    # regression lands here rather than in the developer's own.
    monkeypatch.setattr(workflow_inbox, "DATA_ROOT", None)
    shared = tmp_path / "shared-data"
    monkeypatch.setattr(workflow_inbox, "user_data_dir", lambda _app: str(shared))

    def real_trash(path):
        raise AssertionError(f"{path} reached the real trash")

    for name, module in list(sys.modules.items()):
        if name.startswith("pixlstash") and hasattr(module, "send2trash"):
            monkeypatch.setattr(module, "send2trash", real_trash)
    monkeypatch.setattr(send2trash_package, "send2trash", real_trash)
    data = tmp_path / "user-data"
    user_dir = data / "comfyui-workflows" / "user"
    user_dir.mkdir(parents=True)
    inbox = data / "workflows"
    inbox.mkdir()
    dropped = _t2i_graph()
    dropped["2"]["inputs"]["text"] = "dropped in the inbox"
    (inbox / "dropped.json").write_text(json.dumps(dropped), encoding="utf-8")
    monkeypatch.setattr(server_module.Server, "DEFAULT_MIGRATE_WORKFLOW_TOKENS", True)
    monkeypatch.setattr(server_module.Server, "DEFAULT_WATCH_WORKFLOW_INBOX", True)
    config_path = tmp_path / "config" / "server-config.json"
    config_path.parent.mkdir()
    config = {"port": 8000, "enable_test_hooks": True, "e2e_data_dir": str(data)}
    config_path.write_text(json.dumps(config), encoding="utf-8")

    server = server_module.Server(str(config_path))
    try:
        assert workflow_inbox.workflow_inbox_dir() == str(inbox)
        assert workflow_inbox.workflow_user_dir() == str(user_dir)
        # The grid holds what the moved inbox held, and nothing else.
        (stored,) = server.hub.fetchall("SELECT document FROM workflow_document")
        assert json.loads(stored["document"]) == dropped
        assert (user_dir / workflow_bindings.MIGRATION_MARKER).exists()
        digest = workflow_inbox.content_hash(dropped)
        assert [p.name for p in inbox.iterdir()] == [f"dropped.{digest}.json"]

        with workflow_inbox.INBOX_LOCK:
            workflow_inbox.trash_workflow(str(inbox), "dropped.json", dropped)
        assert list(inbox.iterdir()) == []
        trashed = sorted(p.name for p in (data / "trash").rglob("*.json"))
        assert trashed == [f"dropped (2).{digest}.json", f"dropped.{digest}.json"]
        # Every caller of the real trash is moved, not only the inbox's.
        assert comfyui_module.send2trash is workflow_inbox.send2trash
        assert comfyui_module.send2trash is not real_trash
        # And a module imported after start-up binds the fake as well.
        from send2trash import send2trash as imported_later

        assert imported_later is workflow_inbox.send2trash
        assert not shared.exists()
    finally:
        server.__exit__(None, None, None)


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="needs a user that a mode-000 folder refuses",
)
def test_an_unlistable_folder_does_not_stop_start_up(tmp_path, caplog):
    folder = tmp_path / "user"
    folder.mkdir()
    folder.chmod(0o300)  # writable, so the marker can be taken; not listable
    try:
        assert workflow_bindings.migrate_workflow_folder(str(folder)) == 0
    finally:
        folder.chmod(0o700)
    assert "could not list" in caplog.text.lower()
    # Released, so the next start tries the pass again.
    assert not (folder / workflow_bindings.MIGRATION_MARKER).exists()


@pytest.mark.parametrize(
    "name, image, caption",
    [
        # Exactly where the shipped files carried their tokens.
        (
            "FLUX.2 Klein 9B Edit.json",
            [["76", "inputs", "image"]],
            [["75:74", "inputs", "text"]],
        ),
        # The encoder's text is wired from a primitive; the run fills that.
        ("FLUX.2 Klein 9B T2I.json", [], [["76", "inputs", "value"]]),
        (
            "FLUX.2 Klein 9B Inpaint.json",
            [["1", "inputs", "image"]],
            [["9", "inputs", "text"]],
        ),
        (
            "MiniMax H3 Image Inpaint (PixlStash).json",
            [["1", "inputs", "image"]],
            # The words its prompt enhancer rewrites, not the encoder's wire.
            [["21", "inputs", "replace"]],
        ),
        (
            "Qwen-Image 2.1 Inpaint.json",
            [["1", "inputs", "image"]],
            [["9", "inputs", "prompt"]],
        ),
        (
            "Qwen-Image-Edit 2511 Inpaint.json",
            [["1", "inputs", "image"]],
            [["9", "inputs", "prompt"]],
        ),
        ("FLUX.2 Klein 9B Sheet.json", [], [["6", "inputs", "text"]]),
        (
            "FLUX.2 Klein 9B Sheet from Reference.json",
            [["1", "inputs", "image"]],
            [["6", "inputs", "text"]],
        ),
        # Both encoders read the one prompt node.
        ("MiniMax H3 Image T2I (PixlStash).json", [], [["21", "inputs", "value"]]),
        (
            "MiniMax H3 Image Sheet from Reference (PixlStash).json",
            [["1", "inputs", "image"]],
            [["6", "inputs", "prompt"]],
        ),
        ("Qwen-Image 2.1 Sheet.json", [], [["9", "inputs", "prompt"]]),
        (
            "Qwen-Image 2.1 Sheet from Reference.json",
            [["1", "inputs", "image"]],
            [["9", "inputs", "prompt"]],
        ),
    ],
)
def test_built_ins_carry_no_token_and_are_filled_by_detection(name, image, caption):
    document = _load(BUILT_IN / name)
    assert "{{" not in json.dumps(document)
    assert workflow_bindings.BINDINGS_KEY not in document
    targets = workflow_bindings.run_targets(document)
    paths = {role: [t["path"] for t in found] for role, found in targets.items()}
    assert paths == {"image": image, "caption": caption}


def test_a_run_prompt_is_what_the_prompt_enhancer_rewrites():
    """Wrong if the run cuts the enhancer out (the encoder's wire replaced by the
    words) or the recipe reads its 38 KB instructions as the prompt."""
    graph = _load(BUILT_IN / "MiniMax H3 Image Inpaint (PixlStash).json")
    report = run_service.apply_prompts(graph, "Make the hat purple.", None)
    assert report["unplaced"] == []
    assert graph["6"]["inputs"]["prompt"] == ["23", 0]
    assert graph["21"]["inputs"]["replace"] == "Make the hat purple."
    recipe = extract_generation_info(graph)
    assert recipe["positive_prompt"] == "Make the hat purple."


@pytest.mark.parametrize("name", ["MiniMax H3 Image Inpaint (PixlStash).json"])
def test_a_run_without_the_prompt_enhancer_sends_the_words_as_written(name):
    """Off: the encoder reads the prompt and the enhancer's nodes are gone, its
    9B loader with them. On, or not asked: the graph runs as it is."""
    for enhance in (None, True):
        graph = _load(BUILT_IN / name)
        report = run_service.apply_prompts(graph, "Make the hat purple.", None, enhance)
        assert report["enhancer"] is True
        assert graph["6"]["inputs"]["prompt"] == ["23", 0]
        assert {"20", "21", "22", "23"} <= set(graph)
    graph = _load(BUILT_IN / name)
    report = run_service.apply_prompts(graph, "Make the hat purple.", None, False)
    assert report["enhancer"] is True
    assert graph["6"]["inputs"]["prompt"] == "Make the hat purple."
    # Those four and nothing else: the picture the enhancer also read stays.
    assert set(graph) == set(_load(BUILT_IN / name)) - {"20", "21", "22", "23"}
    assert extract_generation_info(graph)["positive_prompt"] == "Make the hat purple."
    # No prompt sent: the workflow's own words, still without the enhancer.
    graph = _load(BUILT_IN / name)
    run_service.apply_prompts(graph, None, None, False)
    assert (
        graph["6"]["inputs"]["prompt"]
        == _load(BUILT_IN / name)["21"]["inputs"]["replace"]
    )
    # A graph with no enhancer says so, and is left alone.
    graph = _load(BUILT_IN / "MiniMax H3 Image T2I (PixlStash).json")
    before = json.dumps(graph)
    report = run_service.apply_prompts(graph, None, None, False)
    assert (report["enhancer"], json.dumps(graph)) == (False, before)


def test_a_string_replace_whose_find_is_a_link_is_not_the_rewritten_prompt():
    """An enhancer's StringReplace takes ``find`` from a link as well as a
    literal. Wrong if the walk compares a link with the string (a TypeError at
    every start of the run) or reads the replace node as the prompt: the
    TextGenerate's own ``prompt`` is what the run writes."""
    graph = {
        "9": _node("CLIPTextEncode", text=["5", 0]),
        "5": _node("TextGenerate", prompt=["3", 0]),
        "3": _node("StringReplace", string="Rewrite: <p>", find=["12", 0], replace="x"),
        "12": _node("PrimitiveString", value="<p>"),
    }
    assert rewritten_prompt_input(graph, "9", "text") == ("5", "prompt")


# The prompt assist (backend §25): one writer, `apply_prompts`, one reader,
# `split_prompt_assist` behind `extract_generation_info`.
H3 = "minimax_h3_image"


def _assisted(prompt: str, context: str = "photo") -> dict:
    return assemble(H3, context, {}, prompt)


def test_prompt_nodes_that_disagree_report_neither_words_nor_a_stamp():
    """Two positive encoders combined, one carrying a stamp: no one set of
    owner's words, so the stamp is not reported as theirs either."""
    stamp = _assisted("A woman.")
    tail = " " + " ".join(part["text"] for part in stamp["parts"])
    graph = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "x"}},
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "A woman." + tail, "clip": ["1", 1]},
            "_meta": {PROMPT_ASSIST_META: stamp},
        },
        "4": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "A man.", "clip": ["1", 1]},
        },
        "5": {
            "class_type": "ConditioningCombine",
            "inputs": {"conditioning_1": ["2", 0], "conditioning_2": ["4", 0]},
        },
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["1", 1]}},
        "7": {
            "class_type": "KSampler",
            "inputs": {"seed": 1, "model": ["1", 0], "positive": ["5", 0]},
        },
    }
    report = run_service.apply_prompts(graph, None, None)
    assert (report["positive_text"], report["recorded"]) == (None, None)


def test_the_prompt_assist_stamp_round_trips_and_the_recipe_reads_the_words():
    graph = _load(BUILT_IN / "MiniMax H3 Image T2I (PixlStash).json")
    stamp = _assisted("A woman.")
    report = run_service.apply_prompts(graph, "A woman.", None, None, stamp)
    assert report["assist_applied"] is True
    tail = " " + " ".join(part["text"] for part in stamp["parts"])
    assert graph["6"]["inputs"]["prompt"] == "A woman." + tail
    assert graph["6"]["_meta"][PROMPT_ASSIST_META] == stamp
    info = extract_generation_info(graph)
    assert (info["positive_prompt"], info["prompt_assist"]) == ("A woman.", stamp)
    # A replay that leaves the prompt alone reads the words and the stamp back.
    replay = json.loads(json.dumps(graph))
    again = run_service.apply_prompts(replay, None, None)
    assert (again["positive_text"], again["recorded"]) == ("A woman.", stamp)
    assert replay == graph
    # Writing a prompt without the assist drops the stamp with the old text.
    fresh = run_service.apply_prompts(replay, "A man.", None)
    assert replay["6"]["inputs"]["prompt"] == "A man."
    # A fresh run's prompt carries no old stamp, so none is reported.
    assert fresh["recorded"] is None
    assert PROMPT_ASSIST_META not in replay["6"].get("_meta", {})
    # A node outside the written prompt's chain keeps its stamp.
    replay["3"].setdefault("_meta", {})[PROMPT_ASSIST_META] = stamp
    run_service.apply_prompts(replay, "A child.", None)
    assert PROMPT_ASSIST_META in replay["3"]["_meta"]
    assert PROMPT_ASSIST_META not in replay["6"].get("_meta", {})


def test_a_stale_stamp_on_the_encoder_goes_when_the_enhancer_takes_the_words():
    """Words written to the enhancer's input drop the encoder's old stamp."""
    graph = _load(BUILT_IN / "MiniMax H3 Image Inpaint (PixlStash).json")
    graph["6"].setdefault("_meta", {})[PROMPT_ASSIST_META] = _assisted("Old.")
    run_service.apply_prompts(graph, "Make the hat purple.", None, True)
    assert "21" in graph
    assert PROMPT_ASSIST_META not in graph["6"].get("_meta", {})


def _set_prompt(graph: dict, text: str) -> None:
    """Give both encoders of the t2i prompt *text*, as a run does."""
    for node_id in ("6", "22"):
        graph[node_id]["inputs"]["prompt"] = text


def test_a_stamp_that_is_not_the_prompts_end_is_not_trusted():
    graph = _load(BUILT_IN / "MiniMax H3 Image T2I (PixlStash).json")
    stamp = _assisted("A woman.")
    run_service.apply_prompts(graph, "A woman.", None, None, stamp)
    _set_prompt(graph, graph["6"]["inputs"]["prompt"] + " Edited elsewhere.")
    info = extract_generation_info(graph)
    assert info["positive_prompt"] == graph["6"]["inputs"]["prompt"]
    assert info["prompt_assist"] is None
    # Nor one that says it added the whole prompt: the owner said something.
    _set_prompt(graph, " " + " ".join(p["text"] for p in stamp["parts"]))
    assert extract_generation_info(graph)["prompt_assist"] is None


@pytest.mark.parametrize("prompt", [None, "", "   "])
def test_the_prompt_assist_adds_nothing_where_the_run_writes_no_words(prompt):
    graph = _load(BUILT_IN / "MiniMax H3 Image T2I (PixlStash).json")
    before = _load(BUILT_IN / "MiniMax H3 Image T2I (PixlStash).json")
    report = run_service.apply_prompts(graph, prompt, None, None, _assisted("x"))
    assert report["assist_applied"] is False
    if prompt is None:
        assert json.dumps(graph) == json.dumps(before)
    else:
        assert graph["6"]["inputs"]["prompt"] == prompt
        assert PROMPT_ASSIST_META not in graph["6"].get("_meta", {})


def test_with_the_enhancer_cut_the_stamp_is_on_the_encoder():
    """The assist turns a not-asked enhancer off, and the stamp goes where
    the literal is after the cut; an explicit true keeps the enhancer, which
    then rewrites the assisted words, stamped where it reads them."""
    name = BUILT_IN / "MiniMax H3 Image Inpaint (PixlStash).json"
    words = "Make the hat purple."
    graph = _load(name)
    report = run_service.apply_prompts(graph, words, None, None, _assisted(words))
    assert (report["enhancer"], report["enhancer_on"]) == (True, False)
    assert "21" not in graph
    assert graph["6"]["_meta"][PROMPT_ASSIST_META]["parts"]
    assert graph["6"]["inputs"]["prompt"].startswith(words + " Taken by")
    assert extract_generation_info(graph)["positive_prompt"] == words
    graph = _load(name)
    report = run_service.apply_prompts(graph, words, None, True, _assisted(words))
    assert (report["enhancer"], report["enhancer_on"]) == (True, True)
    assert graph["6"]["inputs"]["prompt"] == ["23", 0]
    assert PROMPT_ASSIST_META in graph["21"]["_meta"]
    assert extract_generation_info(graph)["positive_prompt"] == words
    # Not asked and no assist: the enhancer runs, as before.
    graph = _load(name)
    report = run_service.apply_prompts(graph, words, None)
    assert (report["enhancer_on"], "21" in graph) == (True, True)


def test_the_assist_cuts_only_the_positive_enhancer():
    """The assist's words go to the positive prompt, so a negative prompt with
    an enhancer of its own keeps it; the owner's off switch still cuts both."""
    words = "Make the hat purple."

    def with_negative_enhancer():
        graph = _load(BUILT_IN / "MiniMax H3 Image Inpaint (PixlStash).json")
        for at, was in (("31", "21"), ("32", "22"), ("33", "23")):
            graph[at] = json.loads(json.dumps(graph[was]))
        graph["31"]["inputs"]["replace"] = "blurry, low quality"
        graph["32"]["inputs"]["prompt"] = ["31", 0]
        graph["33"]["inputs"]["json_string"] = ["32", 0]
        graph["7"] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"clip": ["4", 0], "text": ["33", 0]},
        }
        return graph

    graph = with_negative_enhancer()
    report = run_service.apply_prompts(graph, words, None, None, _assisted(words))
    assert report["assist_applied"] is True
    assert ("21" in graph, "31" in graph) == (False, True)
    assert report["enhancer_on"] is True
    graph = with_negative_enhancer()
    report = run_service.apply_prompts(graph, words, None, False, _assisted(words))
    assert ("21" in graph, "31" in graph, report["enhancer_on"]) == (
        False,
        False,
        False,
    )


def test_a_stamp_on_another_node_is_not_this_prompts():
    """The run reads only the stamp on the node holding the literal."""
    graph = _load(BUILT_IN / "MiniMax H3 Image T2I (PixlStash).json")
    stamp = _assisted("A woman.")
    tail = " " + " ".join(part["text"] for part in stamp["parts"])
    graph["21"]["inputs"]["value"] = "A woman." + tail
    graph["3"].setdefault("_meta", {})[PROMPT_ASSIST_META] = stamp
    report = run_service.apply_prompts(graph, None, None)
    assert report["recorded"] is None
    assert report["positive_text"] == "A woman." + tail


def test_the_prompt_assist_moves_no_workflow_identity():
    plain = _load(BUILT_IN / "MiniMax H3 Image T2I (PixlStash).json")
    assisted = _load(BUILT_IN / "MiniMax H3 Image T2I (PixlStash).json")
    run_service.apply_prompts(plain, "A woman.", None)
    run_service.apply_prompts(assisted, "A woman.", None, None, _assisted("A woman."))
    assert plain != assisted
    assert structural_hash(plain) == structural_hash(assisted)
    assert topology_hash(plain) == topology_hash(assisted)


def test_every_built_in_with_an_empty_image_has_a_blank_picture_found():
    """Wrong if a built-in feeds an EmptyImage to a conditioning encoder and the
    Run popup's switch is not offered for it, or the detection reads a picture
    the owner loaded as blank."""
    with_empty = [
        path.name
        for path in sorted(BUILT_IN.glob("*.json"))
        if '"EmptyImage"' in path.read_text(encoding="utf-8")
    ]
    found = [
        path.name
        for path in sorted(BUILT_IN.glob("*.json"))
        if blank_picture_inputs(_load(path))
    ]
    assert found == with_empty
    assert found, "no built-in has a blank picture to test with"


def test_an_empty_image_is_a_blank_picture_only_when_the_encoder_is_all_it_feeds():
    """Wrong if a VAE encode's or a sampler's picture is cut as a blank one, or
    a mixed EmptyImage is cut from the encoder alone and left reading the rest."""
    empty = _node("EmptyImage", width=512, height=512, batch_size=1, color=0)
    checkpoint = _node("CheckpointLoaderSimple", ckpt_name="a.safetensors")

    def encoder() -> dict:
        return _node(
            "MiniMaxH3ImageConditioning",
            clip=["3", 1],
            prompt="x",
            **{"images.image_1": ["1", 0]},
        )

    vae = {
        "1": empty,
        "2": _node("VAEEncode", pixels=["1", 0], vae=["3", 0]),
        "3": checkpoint,
    }
    assert blank_picture_inputs(vae) == []
    alone = {"1": empty, "3": checkpoint, "4": encoder()}
    assert blank_picture_inputs(alone) == [("4", "images.image_1")]
    mixed = {**alone, "2": vae["2"]}
    assert blank_picture_inputs(mixed) == []
    # An encoder reading the empty picture on an input that is no image is not
    # one of the encoder's picture inputs.
    not_image = {
        "1": empty,
        "3": checkpoint,
        "4": _node("TextEncodeX", clip=["3", 1], pixels=["1", 0]),
    }
    assert blank_picture_inputs(not_image) == []


def test_a_run_without_the_blank_picture_draws_without_it():
    """Off: the encoder's image input is taken off and the prompt goes in as
    written, and nothing else in the graph changes. On, or not asked: the graph
    runs as saved. A graph with no blank picture reports none and is left alone."""
    name = "MiniMax H3 Image T2I (PixlStash).json"
    saved = _load(BUILT_IN / name)
    for blank in (None, True):
        graph = _load(BUILT_IN / name)
        report = run_service.apply_prompts(
            graph, "a fox", None, None, blank_picture=blank
        )
        assert report["blank_picture"] is True
        # Both encoders carry the one prompt, so both get it.
        assert graph == {
            **saved,
            "6": {**saved["6"], "inputs": {**saved["6"]["inputs"], "prompt": "a fox"}},
            "22": {
                **saved["22"],
                "inputs": {**saved["22"]["inputs"], "prompt": "a fox"},
            },
        }
    graph = _load(BUILT_IN / name)
    report = run_service.apply_prompts(graph, "a fox", None, None, blank_picture=False)
    assert report["blank_picture"] is True
    expected = _load(BUILT_IN / name)
    del expected["6"]["inputs"]["images.image_1"]
    expected["6"]["inputs"]["prompt"] = "a fox"
    expected["22"]["inputs"]["prompt"] = "a fox"
    assert graph == expected
    # The blank picture's own node is left in place, reading nothing.
    assert "20" in graph
    graph = _load(BUILT_IN / "MiniMax H3 Image Inpaint (PixlStash).json")
    before = json.dumps(graph)
    report = run_service.apply_prompts(graph, None, None, None, blank_picture=False)
    assert (report["blank_picture"], json.dumps(graph)) == (False, before)


def test_a_sampler_choice_is_offered_only_where_lcm_meets_a_picture_input():
    """Wrong if the text-to-image graph is offered Euler (it brings the crunch
    back there), a graph with a picture input but no LCM is offered anything, or
    a graph not offered is changed by a request for Euler."""
    t2i = "MiniMax H3 Image T2I (PixlStash).json"
    graph = _load(BUILT_IN / t2i)
    before = json.dumps(graph)
    report = run_service.apply_prompts(graph, None, None, None, sampler="euler")
    assert (report["sampler_choice"], report["sampler"]) == (False, None)
    assert json.dumps(graph) == before
    # Offered on the reference sheet: LCM as saved, and Euler on request.
    name = "MiniMax H3 Image Sheet from Reference (PixlStash).json"
    graph = _load(BUILT_IN / name)
    report = run_service.apply_prompts(graph, None, None, None)
    assert (report["sampler_choice"], report["sampler"]) == (True, "lcm")
    assert graph == _load(BUILT_IN / name)
    run_service.apply_prompts(graph, None, None, None, sampler="lcm")
    assert graph == _load(BUILT_IN / name)
    report = run_service.apply_prompts(graph, None, None, None, sampler="euler")
    assert (report["sampler_choice"], report["sampler"]) == (True, "euler")
    expected = _load(BUILT_IN / name)
    expected["14"] = {
        "class_type": "KSamplerSelect",
        "inputs": {"sampler_name": "euler"},
    }
    assert graph == expected


def test_a_euler_run_changes_only_the_sampler_of_an_lcm_graph_with_a_picture():
    """The KSampler shape: a KSampler on lcm takes euler in place and nothing
    else in the graph moves. A graph on euler already, or with no picture
    input, has nothing to offer and is left alone."""
    name = "MiniMax H3 Image Inpaint (PixlStash).json"
    graph = _load(BUILT_IN / name)
    graph["9"]["inputs"]["sampler_name"] = "lcm"
    saved = json.loads(json.dumps(graph))
    report = run_service.apply_prompts(graph, None, None, None, sampler="euler")
    assert (report["sampler_choice"], report["sampler"]) == (True, "euler")
    assert graph["9"]["inputs"]["sampler_name"] == "euler"
    saved["9"]["inputs"]["sampler_name"] = "euler"
    assert graph == saved
    # Already Euler: not offered, and a request for Euler is a no-op.
    graph = _load(BUILT_IN / name)
    graph["9"]["inputs"]["sampler_name"] = "euler"
    before = json.dumps(graph)
    report = run_service.apply_prompts(graph, None, None, None, sampler="euler")
    assert (report["sampler_choice"], report["sampler"]) == (False, None)
    assert json.dumps(graph) == before
    # LCM with no picture input: not offered.
    graph = _load(BUILT_IN / "MiniMax H3 Image T2I (PixlStash).json")
    graph["9"]["inputs"]["sampler"] = ["14", 0]
    graph["14"]["class_type"] = "SamplerLCM"
    report = run_service.apply_prompts(graph, None, None, None, sampler="euler")
    assert report["sampler_choice"] is False
    assert graph["14"]["class_type"] == "SamplerLCM"


def test_two_picture_inputs_fill_nothing_and_ui_files_are_not_filled():
    graph = _t2i_graph()
    graph["7"] = _node("LoadImage", image="a.png")
    graph["8"] = _node("LoadImage", image="b.png")
    assert workflow_bindings.run_targets(graph)["image"] == []
    ui = _load(UI_FIXTURES / "image_z_image.json")
    assert workflow_bindings.run_targets(ui) == {"image": [], "caption": []}


def test_run_fill_keeps_the_prompt_when_no_caption_is_given():
    graph = _t2i_graph()
    graph["7"] = _node("LoadImage", image="a.png")
    filled = _fill_run_inputs(graph, "upload.png", "")
    assert filled["7"]["inputs"]["image"] == "upload.png"
    assert filled["2"]["inputs"]["text"] == "a cat"
    assert graph["7"]["inputs"]["image"] == "a.png"
    filled = _fill_run_inputs(graph, None, "a dog")
    assert filled["2"]["inputs"]["text"] == "a dog"
    assert filled["3"]["inputs"]["text"] == "blurry"


def test_a_binding_that_no_longer_resolves_is_refused():
    graph = _t2i_graph()
    graph[workflow_bindings.BINDINGS_KEY] = [
        {"role": "image", "node": "9", "path": ["9", "inputs", "image"]}
    ]
    with pytest.raises(workflow_bindings.BindingError):
        _fill_run_inputs(graph, "upload.png", "")
    # A path that is not a list must not index the document as a key.
    targets = {"image": [{"path": "1", "template": None}], "caption": []}
    with pytest.raises(workflow_bindings.BindingError):
        workflow_bindings.fill(graph, targets, {"image": "upload.png"})
    assert graph["1"]["class_type"] == "CheckpointLoaderSimple"


def test_two_positive_prompts_fill_neither():
    # A fixed style prompt combined with the subject prompt: which one is "the"
    # prompt is ambiguous, and overwriting both destroys the style.
    graph = _t2i_graph()
    graph["8"] = _node("CLIPTextEncode", text="oil painting", clip=["1", 1])
    graph["9"] = _node(
        "ConditioningCombine", conditioning_1=["2", 0], conditioning_2=["8", 0]
    )
    graph["4"]["inputs"]["positive"] = ["9", 0]
    assert detect_workflow_io(graph).positive_prompts == ("2", "8")
    assert workflow_bindings.run_targets(graph)["caption"] == []
    filled = _fill_run_inputs(graph, None, "a dog")
    assert filled["8"]["inputs"]["text"] == "oil painting"


def test_a_string_holding_both_tokens_gets_both_values():
    graph = _t2i_graph()
    graph["2"]["inputs"]["text"] = "file {{image_path}} of {{caption}}"
    migrated, _ = workflow_bindings.migrate_placeholders(graph)
    filled = _fill_run_inputs(migrated, "up.png", "a cat")
    assert filled["2"]["inputs"]["text"] == "file up.png of a cat"
    filled = _fill_run_inputs(migrated, "up.png", "")
    assert filled["2"]["inputs"]["text"] == "file up.png of "


@pytest.fixture
def import_route(tmp_path, monkeypatch):
    user_dir = tmp_path / "user"
    built_in = tmp_path / "built-in"
    built_in.mkdir()
    monkeypatch.setattr(comfyui_module, "workflow_user_dir", lambda: str(user_dir))
    monkeypatch.setattr(
        comfyui_module,
        "_workflow_dirs",
        lambda: [("user", str(user_dir)), ("built-in", str(built_in))],
    )
    # Never the machine's own inbox or trash.
    inbox = tmp_path / "workflows"
    trash = tmp_path / "trash"
    trash.mkdir()

    def fake_trash(path):
        shutil.move(path, trash / os.path.basename(path))

    monkeypatch.setattr(workflow_inbox, "workflow_inbox_dir", lambda: str(inbox))
    monkeypatch.setattr(workflow_inbox, "send2trash", fake_trash)
    monkeypatch.setattr(comfyui_module, "send2trash", fake_trash)
    hub = HubDatabase(str(tmp_path / "hub.db"))
    server = MagicMock()
    server.hub = hub
    server.vault.library_uuid = None
    endpoint = _route(comfyui_module.create_router(server), "/comfyui/workflows/import")

    def call(**payload):
        return endpoint(_request(), payload)

    call.inbox = inbox
    call.trash = trash
    call.store = lambda name, workflow: comfyui_module.store_inbox_workflow(
        hub, name, workflow
    )
    call.delete = _route(
        comfyui_module.create_router(server),
        "/comfyui/workflows/{workflow_name}",
        "DELETE",
    )
    delete_workflow = _route(
        workflows_module.create_router(server), "/workflows/{workflow_id}", "DELETE"
    )
    call.delete_workflow = lambda workflow_id: delete_workflow(_request(), workflow_id)
    card = _route(
        comfyui_module.create_router(server), "/comfyui/workflows/{workflow_name}/card"
    )
    call.card = lambda name: card(_request(), name)
    try:
        yield call, user_dir, built_in, hub
    finally:
        hub.close()


def _manual(hub) -> dict:
    """``{workflow id: (name, origin, document)}`` of every manual workflow."""
    return {
        row["workflow_id"]: (row["name"], row["origin"], json.loads(row["document"]))
        for row in hub.fetchall(
            "SELECT d.workflow_id, d.origin, d.document, a.name "
            "FROM workflow_document d LEFT JOIN workflow_group_attr a "
            "ON a.workflow_id = d.workflow_id"
        )
    }


def test_an_import_is_a_manual_workflow_holding_the_document_unchanged(import_route):
    """No file, no filing: the document is the workflow, and joins no card.

    Unchanged but for the tag an editor document carries its own id in.
    """
    call, user_dir, _built_in, hub = import_route
    graph = _t2i_graph()
    graph["7"] = _node("LoadImage", image="a.png")

    body = call(name="flow", workflow=graph)

    assert (body["name"], body["matched"]) == ("flow", False)
    assert body["workflow_id"].startswith("manual:")
    assert manual_document(hub, body["workflow_id"]) == graph
    assert _manual(hub)[body["workflow_id"]] == ("flow", "import", graph)
    ui = _load(UI_FIXTURES / "image_z_image.json")
    # An editor document gains one key: its id, replacing a tag it came with.
    ui["extra"][WORKFLOW_TAG_KEY] = "manual:" + "f" * 32
    ui_id = call(name="ui", workflow=ui)["workflow_id"]
    assert manual_document(hub, ui_id) == stamp_workflow_id(ui, ui_id)
    assert manual_document(hub, ui_id)["extra"][WORKFLOW_TAG_KEY] == ui_id
    assert not user_dir.exists()
    for table in ("workflow_file", "workflow_variant", "workflow_recipe"):
        assert hub.fetchone(f"SELECT COUNT(*) FROM {table}")[0] == 0, table


def _moved(ui: dict) -> dict:
    """*ui* as ComfyUI exports it after the canvas was rearranged and tidied."""
    moved = copy.deepcopy(ui)
    moved["id"] = "another-file-id"
    moved["revision"] = 7
    moved["groups"] = [{"title": "Sampling", "bounding": [0, 0, 10, 10]}]
    moved["extra"] = {"ds": {"scale": 2.5, "offset": [40, -12]}}
    moved["last_link_id"] = 999
    for node in moved["nodes"]:
        node["pos"] = [node["pos"][0] + 300, node["pos"][1] - 80]
        node["size"] = [123, 456]
        node["color"] = "#223"
        node["title"] = f"Renamed {node['id']}"
        node["order"] = 99
        node.setdefault("properties", {})["Node name for S&R"] = "Other"
        node["properties"]["ver"] = "9.9.9"
        if node["type"] == "MarkdownNote":
            node["widgets_values"] = ["A note says something else now"]
        for slot in node.get("inputs") or []:
            slot["label"] = "relabelled"
            slot["localized_name"] = "umbenannt"
    moved["nodes"].reverse()
    return moved


def _ui_node(ui: dict, node_type: str) -> dict:
    return next(node for node in ui["nodes"] if node["type"] == node_type)


def test_runnable_identity_ignores_layout_and_nothing_a_run_reads():
    """A layout-only change is the same workflow; a run-visible change is not."""
    identity = workflow_bindings.runnable_identity
    ui = _load(UI_FIXTURES / "image_z_image.json")
    assert identity(_moved(ui)) == identity(ui)
    # The tag every stored document carries is no difference either.
    assert identity(stamp_workflow_id(ui, "manual:" + "a" * 32)) == identity(ui)

    save = copy.deepcopy(ui)
    _ui_node(save, "SaveImage")["widgets_values"] = ["another-prefix"]
    bypassed = copy.deepcopy(ui)
    _ui_node(bypassed, "SaveImage")["mode"] = 4
    rewired = copy.deepcopy(ui)
    rewired["links"][0][2] = 1
    subgraph = copy.deepcopy(ui)
    inner = subgraph["definitions"]["subgraphs"][0]["nodes"][0]
    inner["widgets_values"] = ["something else", *inner["widgets_values"][1:]]
    for changed in (save, bypassed, rewired, subgraph):
        assert identity(changed) != identity(ui)
        # Moving it as well does not hide the change.
        assert identity(_moved(changed)) != identity(ui)

    # A legacy group node's definition, keyed by its name, is a graph too:
    # moving a node inside it is layout, changing a value inside it is not.
    def grouped(seed, x):
        doc = copy.deepcopy(ui)
        doc["extra"] = {
            "groupNodes": {
                "Sampler pair": {
                    "nodes": [
                        {
                            "type": "KSampler",
                            "pos": [x, 0],
                            "size": [300, 200],
                            "title": f"Sampler at {x}",
                            "index": 0,
                            "widgets_values": [seed, "fixed", 20],
                        }
                    ],
                    "links": [],
                    "external": [],
                }
            }
        }
        return doc

    assert identity(grouped(1, 640)) == identity(grouped(1, 0))
    assert identity(grouped(2, 0)) != identity(grouped(1, 0))
    assert identity(grouped(1, 0)) != identity(ui)

    # A subgraph's nodes are not shape-checked: an odd `type` there is keyed,
    # never raised on.
    odd = copy.deepcopy(ui)
    odd["definitions"]["subgraphs"][0]["nodes"][0]["type"] = ["odd"]
    assert identity(odd) != identity(ui)

    graph = _t2i_graph()
    retitled = copy.deepcopy(graph)
    retitled["2"]["_meta"] = {"title": "Positive"}
    reordered = dict(reversed(list(retitled.items())))
    assert identity(reordered) == identity(graph)
    for path, value in (
        (("2", "text"), "a dog"),
        (("1", "ckpt_name"), "other.safetensors"),
        (("2", "clip"), ["1", 0]),
    ):
        changed = copy.deepcopy(graph)
        changed[path[0]]["inputs"][path[1]] = value
        assert identity(changed) != identity(graph), path
    seeded = copy.deepcopy(graph)
    seeded["9"] = _node("KSampler", seed=1, model=["1", 0])
    reseeded = copy.deepcopy(seeded)
    reseeded["9"]["inputs"]["seed"] = 2
    assert identity(reseeded) != identity(seeded)


def _refused(call, **payload) -> dict:
    with pytest.raises(HTTPException) as refused:
        call(**payload)
    assert refused.value.status_code == 409, refused.value.detail
    return refused.value.detail


def test_an_import_of_a_workflow_already_here_is_refused_naming_it(import_route):
    """A 409 naming the workflow it already is, and nothing stored; a name is
    still no key, so a different graph under a taken name is stored."""
    call, _user_dir, _built_in, hub = import_route
    first = call(name="flow", workflow=_t2i_graph())["workflow_id"]
    detail = _refused(call, name="flow again", workflow=_t2i_graph())
    assert detail == {
        "code": "workflow_exists",
        "message": "This workflow is already here as flow.",
        "workflow_id": first,
        "name": "flow",
        "hidden": False,
    }
    other = _t2i_graph()
    other["2"]["inputs"]["text"] = "a dog"
    second = call(name="flow", workflow=other)["workflow_id"]
    assert set(_manual(hub)) == {first, second}

    ui = _load(UI_FIXTURES / "image_z_image.json")
    ui_id = call(name="ui", workflow=ui)["workflow_id"]
    assert _refused(call, name="moved", workflow=_moved(ui))["workflow_id"] == ui_id
    assert set(_manual(hub)) == {first, second, ui_id}


def test_an_edited_workflow_takes_its_original_again(import_route):
    """Compared with the saved head: once the workflow is saved over, the
    original is a different workflow and is stored. Waiting changes are not a
    save."""
    call, _user_dir, _built_in, hub = import_route
    first = call(name="flow", workflow=_t2i_graph())["workflow_id"]
    edited = _t2i_graph()
    edited["2"]["inputs"]["text"] = "an edited cat"
    comfyui_module.store_over_workflow(hub, first, edited, "run", expected_version=1)
    again = call(name="flow", workflow=_t2i_graph())["workflow_id"]
    assert again != first
    assert _refused(call, name="x", workflow=edited)["workflow_id"] == first


def test_a_hidden_workflow_still_refuses_and_says_it_is_hidden(import_route):
    call, _user_dir, _built_in, hub = import_route
    first = call(name="flow", workflow=_t2i_graph())["workflow_id"]
    set_group_hidden(hub, first, True)
    detail = _refused(call, name="flow", workflow=_t2i_graph())
    assert (detail["workflow_id"], detail["hidden"]) == (first, True)


def test_an_api_graph_matches_the_conversion_stored_beside_an_editor_one(
    import_route,
):
    call, _user_dir, _built_in, hub = import_route
    ui_id = call(name="ui", workflow=_load(UI_FIXTURES / "image_z_image.json"))[
        "workflow_id"
    ]
    graph = _t2i_graph()
    # Before the conversion is stored, the API graph is a workflow of its own.
    assert call(name="api", workflow=graph)["workflow_id"] != ui_id
    other = _t2i_graph()
    other["2"]["inputs"]["text"] = "a converted cat"
    set_manual_api_document(hub, [ui_id], other)
    assert _refused(call, name="api", workflow=other)["workflow_id"] == ui_id


def test_an_unfileable_or_too_deep_import_is_handled(import_route):
    call, _user_dir, _built_in, hub = import_route
    # Reducing this raises AttributeError, not WorkflowGraphError: the
    # workflow is still stored, it just has no topology.
    odd = {
        "nodes": [{"id": 1, "type": "SaveImage"}],
        "links": [],
        "definitions": ["x"],
    }
    body = call(name="odd", workflow=odd)
    assert manual_document(hub, body["workflow_id"]) == stamp_workflow_id(
        odd, body["workflow_id"]
    )

    deep = current = {}
    for _ in range(5000):
        current["n"] = {}
        current = current["n"]
    # Inside a node, so it is a workflow until it is compared.
    deep = {"1": {"class_type": "SaveImage", "inputs": deep}}
    with pytest.raises(HTTPException) as refused:
        call(name="deep", workflow=deep)
    assert refused.value.status_code == 400
    assert refused.value.detail == "Workflow JSON nests too deeply"
    assert [name for name, _o, _d in _manual(hub).values()] == ["odd"]


@pytest.mark.parametrize(
    "document",
    [
        {"name": "package", "version": "1.0.0", "dependencies": {}},
        {},
        {"nodes": [], "links": []},
        {"nodes": [{"id": 1}], "links": []},
        {"nodes": [{"type": "SaveImage"}], "links": []},
        {"nodes": [{"id": 1, "type": "SaveImage"}], "links": {}},
        {"nodes": [{"id": 1, "type": "SaveImage"}], "links": None, "state": {}},
        {"nodes": ["SaveImage"], "links": []},
        # React Flow and n8n exports: nodes with an id and type, but no links.
        {"nodes": [{"id": "1", "type": "input"}], "edges": []},
        {"nodes": [{"id": "a", "type": "n8n-nodes-base.start"}], "connections": {}},
        {"1": {"class_type": "SaveImage", "inputs": {}}, "version": 2},
        {"1": {"class_type": "SaveImage"}},
        {"prompt": {"1": {"inputs": {}}}},
    ],
)
def test_a_document_that_is_not_a_workflow_is_refused(import_route, document):
    call, _user_dir, _built_in, hub = import_route
    with pytest.raises(HTTPException) as refused:
        call(name="unrelated", workflow=document)
    assert refused.value.status_code == 400
    assert "not a ComfyUI workflow" in refused.value.detail
    assert _manual(hub) == {}


def test_both_formats_are_accepted_with_pixlstash_keys_or_a_prompt_wrapper():
    graph = _t2i_graph()
    check_comfy_workflow(graph)
    check_comfy_workflow({**graph, "pixlstash_output_nodes": ["6"]})
    check_comfy_workflow({"prompt": graph, "extra_data": {}})
    # Schema version 1 leaves out an empty links list.
    node = {"id": 1, "type": "SaveImage"}
    check_comfy_workflow({"version": 1, "state": {"lastNodeId": 1}, "nodes": [node]})
    check_comfy_workflow({"last_node_id": 1, "nodes": [node]})


@pytest.mark.parametrize(
    "path",
    sorted(BUILT_IN.glob("*.json")) + sorted(UI_FIXTURES.glob("*.json")),
    ids=lambda path: path.name,
)
def test_every_shipped_and_fixture_workflow_is_accepted(path):
    check_comfy_workflow(_load(path))


def test_a_refusal_names_the_node_id_and_cuts_a_long_key_short():
    nodes = [{"id": 1, "type": "SaveImage"}, {"id": 7}]
    with pytest.raises(NotAWorkflowError, match="node '7' has no type"):
        check_comfy_workflow({"nodes": nodes, "links": []})
    graph = {**_t2i_graph(), "x" * 5000: 1}
    with pytest.raises(NotAWorkflowError) as refused:
        check_comfy_workflow(graph)
    assert len(str(refused.value)) < 200


def test_deleting_a_workflow_removes_its_migration_backup(import_route):
    call, user_dir, _built_in, _hub = import_route
    user_dir.mkdir()
    (user_dir / "old.json").write_text("{}", encoding="utf-8")
    (user_dir / "old.json.pre-bindings").write_text("{}", encoding="utf-8")
    call.delete("old")
    assert sorted(p.name for p in user_dir.iterdir()) == []


def test_an_imported_tokened_file_is_stored_migrated(import_route):
    call, _user_dir, _built_in, hub = import_route
    graph = _t2i_graph()
    graph["2"]["inputs"]["text"] = "{{caption}}"
    stored = manual_document(hub, call(name="old", workflow=graph)["workflow_id"])
    assert stored[workflow_bindings.BINDINGS_KEY][0]["path"] == ["2", "inputs", "text"]


def _inbox_names(call) -> list[str]:
    return sorted(p.name for p in call.inbox.iterdir())


def test_a_file_in_the_inbox_is_imported_and_named_by_its_content(import_route):
    call, user_dir, _built_in, hub = import_route
    call.inbox.mkdir()
    graph = _t2i_graph()
    (call.inbox / "flow.json").write_text(json.dumps(graph), encoding="utf-8")
    digest = workflow_inbox.content_hash(graph)

    assert workflow_inbox.reconcile(str(call.inbox), call.store) == 1
    assert list(_manual(hub).values()) == [("flow", "inbox", graph)]
    assert not user_dir.exists()
    assert _inbox_names(call) == [f"flow.{digest}.json"]

    # Idempotent - a restart reads every file again and imports nothing - and
    # a file already named by its hash is not renamed again.
    assert workflow_inbox.reconcile(str(call.inbox), call.store) == 0
    assert _inbox_names(call) == [f"flow.{digest}.json"]
    assert len(_manual(hub)) == 1

    # A different workflow under a taken name is a workflow of its own.
    other = _t2i_graph()
    other["2"]["inputs"]["text"] = "a dog"
    (call.inbox / "flow.json").write_text(json.dumps(other), encoding="utf-8")
    assert workflow_inbox.reconcile(str(call.inbox), call.store) == 1

    # An inbox: removing its files never deletes a workflow.
    for path in call.inbox.iterdir():
        path.unlink()
    assert workflow_inbox.reconcile(str(call.inbox), call.store) == 0
    assert sorted(d["2"]["inputs"]["text"] for _n, _o, d in _manual(hub).values()) == [
        "a cat",
        "a dog",
    ]


def test_a_broken_inbox_file_is_left_and_the_rest_imported(import_route, caplog):
    call, _user_dir, _built_in, hub = import_route
    call.inbox.mkdir()
    (call.inbox / "broken.json").write_text("{not json", encoding="utf-8")
    (call.inbox / "list.json").write_text("[]", encoding="utf-8")
    (call.inbox / "other.json").write_text('{"name": "x"}', encoding="utf-8")
    (call.inbox / "fine.json").write_text(json.dumps(_t2i_graph()), encoding="utf-8")
    assert workflow_inbox.reconcile(str(call.inbox), call.store) == 1
    for left in ("broken.json", "list.json", "other.json"):
        assert left in caplog.text and left in _inbox_names(call)
    assert [name for name, _o, _d in _manual(hub).values()] == ["fine"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_a_named_pipe_in_the_inbox_is_not_read(import_route):
    """Opening a named pipe to read waits for a writer, and the inbox lock is
    held while it reads."""
    call, _user_dir, _built_in, _hub = import_route
    call.inbox.mkdir()
    (call.inbox / "fine.json").write_text(json.dumps(_t2i_graph()), encoding="utf-8")

    with named_pipe(str(call.inbox / "pipe.json")) as freed:
        imported = workflow_inbox.reconcile(str(call.inbox), call.store)

    assert freed == [], "the inbox opened the named pipe"
    assert imported == 1


def test_deleting_a_workflow_trashes_it_by_way_of_the_inbox(import_route):
    call, _user_dir, _built_in, hub = import_route
    graph = _t2i_graph()
    call.inbox.mkdir()
    (call.inbox / "flow.json").write_text(json.dumps(graph), encoding="utf-8")
    workflow_inbox.reconcile(str(call.inbox), call.store)
    (workflow_id,) = _manual(hub)
    digest = workflow_inbox.content_hash(graph)
    # A copy dropped under another name carries the same hash and goes too, or
    # the next start would import the deleted workflow again: the inbox is
    # this workflow's.
    (call.inbox / f"copy.{digest}.json").write_text(json.dumps(graph), encoding="utf-8")
    # And one the watcher has not renamed yet.
    (call.inbox / "fresh.json").write_text(json.dumps(graph), encoding="utf-8")

    deleted = call.delete_workflow(workflow_id)
    assert (deleted.deleted, deleted.workflow_id) == ("flow", workflow_id)
    assert _manual(hub) == {}
    assert (
        hub.fetchone(
            "SELECT 1 FROM workflow_group_attr WHERE workflow_id = ?", (workflow_id,)
        )
        is None
    )
    assert _inbox_names(call) == []
    assert sorted(p.name for p in call.trash.iterdir()) == [
        f"copy.{digest}.json",
        f"flow (2).{digest}.json",
        f"flow.{digest}.json",
        "fresh.json",
    ]
    assert _load(call.trash / f"flow.{digest}.json") == graph

    # Restoring it from the trash puts it back in the inbox, under its name.
    shutil.move(call.trash / f"flow.{digest}.json", call.inbox)
    assert workflow_inbox.reconcile(str(call.inbox), call.store) == 1
    assert list(_manual(hub).values()) == [("flow", "inbox", graph)]


def test_deleting_a_workflow_leaves_another_live_copys_inbox_file(import_route):
    """Identical copies are allowed, so an inbox file of the same content can
    be another live workflow's: a delete sweeps only what it owns."""
    call, _user_dir, _built_in, hub = import_route
    graph = _t2i_graph()
    imported = call(name="flow", workflow=graph)["workflow_id"]
    call.inbox.mkdir()
    (call.inbox / "flow.json").write_text(json.dumps(graph), encoding="utf-8")
    workflow_inbox.reconcile(str(call.inbox), call.store)
    (dropped,) = set(_manual(hub)) - {imported}
    digest = workflow_inbox.content_hash(graph)

    call.delete_workflow(imported)

    assert _inbox_names(call) == [f"flow.{digest}.json"]
    assert [p.name for p in call.trash.iterdir()] == [f"flow (2).{digest}.json"]
    assert workflow_inbox.reconcile(str(call.inbox), call.store) == 0
    assert list(_manual(hub)) == [dropped]


def test_deleting_an_adopted_workflow_trashes_its_file_and_never_a_built_in(
    import_route,
):
    """A workflow data step 7 made of a user file takes the file with it, or
    the file would still list and could be made a workflow again; a built-in
    made a workflow is shipped data and its file is never touched."""
    call, user_dir, built_in, hub = import_route
    user_dir.mkdir()
    graph = _t2i_graph()
    (user_dir / "old.json").write_text(json.dumps(graph), encoding="utf-8")
    adopted = create_manual_workflow(hub, "old", graph, "import")
    with hub.transaction() as conn:
        workflow_origin.upsert(
            conn, workflow_origin.FILE_ORIGIN, "old.json", adopted, None, None
        )
    shipped = _t2i_graph()
    shipped["2"]["inputs"]["text"] = "shipped"
    (built_in / "Shipped.json").write_text(json.dumps(shipped), encoding="utf-8")

    # Built-ins only: a user file is not made a workflow by name.
    with pytest.raises(HTTPException) as refused:
        call.card("old.json")
    assert refused.value.status_code == 404
    builtin_id = call.card("Shipped.json")["workflow_id"]

    call.delete_workflow(adopted)
    assert not (user_dir / "old.json").exists()
    assert [_load(p) for p in call.trash.iterdir()] == [graph]
    call.delete_workflow(builtin_id)
    assert _load(built_in / "Shipped.json") == shipped
    assert _manual(hub) == {}


def test_a_built_in_made_a_workflow_is_matched_by_the_inbox(import_route):
    """Its origin row carries the content hash, so the same content dropped in
    the watched folder is that workflow, not a second one."""
    call, _user_dir, built_in, hub = import_route
    shipped = _t2i_graph()
    shipped["2"]["inputs"]["text"] = "shipped"
    (built_in / "Shipped.json").write_text(json.dumps(shipped), encoding="utf-8")
    builtin_id = call.card("Shipped.json")["workflow_id"]
    call.inbox.mkdir()
    (call.inbox / "copy.json").write_text(json.dumps(shipped), encoding="utf-8")
    workflow_inbox.reconcile(str(call.inbox), call.store)
    assert list(_manual(hub)) == [builtin_id]


def test_a_built_in_is_stored_with_its_origin_or_not_at_all(import_route, monkeypatch):
    """One transaction: a failed origin write leaves no workflow behind for
    the next ask to store a second time."""
    call, _user_dir, built_in, hub = import_route
    (built_in / "Shipped.json").write_text(json.dumps(_t2i_graph()), encoding="utf-8")

    def refuse(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(workflow_origin, "upsert", refuse)
    with pytest.raises(sqlite3.OperationalError):
        call.card("Shipped.json")
    assert _manual(hub) == {}


def test_a_document_past_the_size_cap_is_refused(import_route, monkeypatch):
    call, _user_dir, _built_in, hub = import_route
    monkeypatch.setattr(comfyui_module, "MAX_WORKFLOW_FILE_BYTES", 50)
    with pytest.raises(HTTPException) as refused:
        call(name="big", workflow=_t2i_graph())
    assert refused.value.status_code == 413
    assert _manual(hub) == {}


def test_a_workflow_deleted_twice_at_once_is_a_404(import_route, monkeypatch):
    """The second of two concurrent deletes finds the row gone: a 404, never
    a 500 out of reading a row that is not there."""
    call, _user_dir, _built_in, hub = import_route
    workflow_id = call(name="flow", workflow=_t2i_graph())["workflow_id"]
    call.delete_workflow(workflow_id)
    # As if this request had found it before the other one deleted it.
    monkeypatch.setattr(
        workflows_module, "find_workflow", lambda *a, **k: Workflow(workflow_id)
    )
    with pytest.raises(HTTPException) as gone:
        call.delete_workflow(workflow_id)
    assert gone.value.status_code == 404


def test_deleting_an_inbox_workflow_lets_its_content_back_in(import_route):
    """The inbox origin row goes with the workflow, so a restore re-imports."""
    call, _user_dir, _built_in, hub = import_route
    graph = _t2i_graph()
    call.inbox.mkdir()
    (call.inbox / "flow.json").write_text(json.dumps(graph), encoding="utf-8")
    workflow_inbox.reconcile(str(call.inbox), call.store)
    (workflow_id,) = _manual(hub)
    digest = workflow_inbox.content_hash(graph)
    # Edited in place: the name still carries the old hash.
    edited = _t2i_graph()
    edited["2"]["inputs"]["text"] = "an edited cat"
    (call.inbox / f"flow.{digest}.json").write_text(
        json.dumps(edited), encoding="utf-8"
    )

    call.delete_workflow(workflow_id)

    assert hub.fetchone("SELECT COUNT(*) FROM workflow_origin")[0] == 0
    assert _load(call.inbox / f"flow.{digest}.json") == edited
    assert [p.name for p in call.trash.iterdir()] == [f"flow (2).{digest}.json"]
    assert _load(call.trash / f"flow (2).{digest}.json") == graph
    assert workflow_inbox.reconcile(str(call.inbox), call.store) == 1
    assert [d for _n, _o, d in _manual(hub).values()] == [edited]
    shutil.move(call.trash / f"flow (2).{digest}.json", call.inbox)
    assert workflow_inbox.reconcile(str(call.inbox), call.store) == 1


def test_a_workflow_the_trash_refuses_is_kept(import_route, monkeypatch):
    call, _user_dir, _built_in, hub = import_route
    workflow_id = call(name="flow", workflow=_t2i_graph())["workflow_id"]

    def no_trash(path):
        raise OSError("no trash on this mount")

    monkeypatch.setattr(workflow_inbox, "send2trash", no_trash)
    with pytest.raises(HTTPException) as refused:
        call.delete_workflow(workflow_id)
    assert refused.value.status_code == 500
    assert manual_document(hub, workflow_id) == _t2i_graph()


def test_an_unreadable_stored_workflow_is_trashed_as_it_is(import_route):
    call, user_dir, _built_in, _hub = import_route
    user_dir.mkdir()
    (user_dir / "broken.json").write_text("{not json", encoding="utf-8")
    call.delete("broken")
    assert not (user_dir / "broken.json").exists()
    assert (call.trash / "broken.json").read_text(encoding="utf-8") == "{not json"


def _stored(user_dir, name="flow"):
    user_dir.mkdir(exist_ok=True)
    (user_dir / f"{name}.json").write_text(json.dumps(_t2i_graph()), encoding="utf-8")


def test_a_stored_workflow_windows_holds_is_refused_before_any_trash_copy(
    import_route, monkeypatch
):
    """A held file fails the rename aside, so a retry trashes just one copy (#1989)."""
    call, user_dir, _built_in, _hub = import_route
    _stored(user_dir)
    held = str(user_dir / "flow.json")
    replace = os.replace

    def locked(src, dst):
        if os.fspath(src) == held:
            raise PermissionError(13, "in use by another process", held)
        replace(src, dst)

    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(HTTPException) as refused:
        call.delete("flow")
    assert refused.value.status_code == 500
    assert (user_dir / "flow.json").exists()
    assert list(call.trash.iterdir()) == []

    monkeypatch.setattr(os, "replace", replace)
    call.delete("flow")
    assert sorted(os.listdir(user_dir)) == []
    assert len(list(call.trash.iterdir())) == 1


def test_a_stored_workflow_whose_file_stays_is_still_deleted(
    import_route, monkeypatch, caplog
):
    """Once the trash copy exists, a failed remove is a warning, not a 500."""
    call, user_dir, _built_in, _hub = import_route
    _stored(user_dir)

    def stuck(path):
        raise PermissionError(13, "in use by another process", path)

    monkeypatch.setattr(os, "remove", stuck)
    with caplog.at_level(logging.WARNING):
        result = call.delete("flow")
    assert result["status"] == "success"
    (leftover,) = os.listdir(user_dir)
    assert leftover.startswith("flow.json.")
    assert leftover.endswith(comfyui_module.DELETING_SUFFIX)
    assert len(list(call.trash.iterdir())) == 1
    assert "could not be removed" in caplog.text
    # Not .json: the leftover no longer lists, so there is nothing to retry.
    with pytest.raises(HTTPException) as gone:
        call.delete("flow")
    assert gone.value.status_code == 404


def test_a_stored_workflow_the_trash_refuses_is_put_back(import_route, monkeypatch):
    call, user_dir, _built_in, _hub = import_route
    _stored(user_dir)

    def no_trash(path):
        raise OSError("no trash on this mount")

    monkeypatch.setattr(workflow_inbox, "send2trash", no_trash)
    with pytest.raises(HTTPException) as refused:
        call.delete("flow")
    assert refused.value.status_code == 500
    assert os.listdir(user_dir) == ["flow.json"]
    assert _load(user_dir / "flow.json") == _t2i_graph()


def test_a_put_back_keeps_the_files_own_spelling(import_route, monkeypatch):
    """Asked for as ``Flow``, ``flow.json`` comes back as ``flow.json``."""
    _call, user_dir, _built_in, _hub = import_route
    _stored(user_dir)
    spelled = os.path.join(str(user_dir), "Flow.json")
    monkeypatch.setattr(
        comfyui_module, "_load_workflow_json", lambda path: _t2i_graph()
    )

    def no_trash(path):
        raise OSError("no trash on this mount")

    replace, moves = os.replace, []

    def recorded(src, dst):
        moves.append((os.path.basename(src), os.path.basename(dst)))
        replace(src, dst)

    monkeypatch.setattr(workflow_inbox, "send2trash", no_trash)
    monkeypatch.setattr(os, "replace", recorded)
    with pytest.raises(OSError, match="no trash"):
        comfyui_module._trash_stored_workflow(spelled, "Flow.json")
    # Both ways by the file's own name, which a case-sensitive test disk
    # would otherwise hide by failing the first rename.
    assert [moves[0][0], moves[-1][1]] == ["flow.json", "flow.json"]
    assert os.listdir(user_dir) == ["flow.json"]


def test_a_put_back_that_fails_names_where_the_workflow_is(
    import_route, monkeypatch, caplog
):
    call, user_dir, _built_in, _hub = import_route
    _stored(user_dir)
    replace = os.replace

    def no_trash(path):
        raise OSError("no trash on this mount")

    def no_put_back(src, dst):
        if os.fspath(src).endswith(comfyui_module.DELETING_SUFFIX):
            raise PermissionError(13, "in use by another process", src)
        replace(src, dst)

    monkeypatch.setattr(workflow_inbox, "send2trash", no_trash)
    monkeypatch.setattr(os, "replace", no_put_back)
    with caplog.at_level(logging.ERROR), pytest.raises(HTTPException):
        call.delete("flow")
    (leftover,) = os.listdir(user_dir)
    assert leftover in caplog.text
    assert "no trash on this mount" in caplog.text


def test_the_watcher_imports_a_file_put_in_the_inbox(import_route, monkeypatch):
    call, _user_dir, _built_in, _hub = import_route
    monkeypatch.setattr(workflow_inbox, "_DEBOUNCE_S", 0.05)
    watcher = workflow_inbox.WorkflowInboxWatcher(str(call.inbox), call.store)
    watcher.start()
    try:
        (call.inbox / "dropped.json").write_text(
            json.dumps(_t2i_graph()), encoding="utf-8"
        )
        digest = workflow_inbox.content_hash(_t2i_graph())
        deadline = time.monotonic() + 10
        # The rename is the last thing a reconcile does.
        while not (call.inbox / f"dropped.{digest}.json").exists():
            assert time.monotonic() < deadline, "the watcher never imported the file"
            time.sleep(0.05)
    finally:
        watcher.stop()
    assert list(_manual(_hub).values()) == [("dropped", "inbox", _t2i_graph())]


class _TimerThatCannotStart(threading.Timer):
    """A debounce timer that cannot start its thread, as when none are left."""

    def start(self):
        raise RuntimeError("can't start new thread")


def test_a_timer_that_cannot_start_leaves_the_pending_reconcile(tmp_path, monkeypatch):
    reconciled = threading.Event()
    monkeypatch.setattr(workflow_inbox, "_DEBOUNCE_S", 0.2)
    monkeypatch.setattr(
        workflow_inbox, "reconcile", lambda folder, store: reconciled.set()
    )
    watcher = workflow_inbox.WorkflowInboxWatcher(str(tmp_path), store=None)
    watcher.start()
    try:
        watcher._schedule()
        with monkeypatch.context() as patch:
            patch.setattr(threading, "Timer", _TimerThatCannotStart)
            with pytest.raises(RuntimeError):
                watcher._schedule()
        assert reconciled.wait(timeout=5), "the pending reconcile was cancelled"
    finally:
        watcher.stop()


# ---------------------------------------------------------------------------
# How each picture input is filled (#1305)
# ---------------------------------------------------------------------------


def _two_input_graph(bound: str | None = "81") -> dict:
    """Flux2BasicEdit's shape: two inputs, both titled Load Image.

    *bound* is the input the old import dialog put its token on, stored the way
    the migration leaves it: a binding, and a neutral value in its place.
    """
    graph = _t2i_graph()
    for node_id in ("76", "81"):
        graph[node_id] = _node("LoadImage", image="Logo.png")
        graph[node_id]["_meta"] = {"title": "Load Image"}
    if bound:
        graph = workflow_bindings.migrate_placeholders(
            {**graph, bound: _node("LoadImage", image="{{image_path}}")}
        )[0]
        graph[bound]["_meta"] = {"title": "Load Image"}
    return graph


def _inputs(graph: dict) -> dict[str, str]:
    found = detect_workflow_io(graph)
    return dict(zip(found.picture_inputs, found.picture_input_classes))


def _modes(resolved) -> dict[str, tuple]:
    return {item.node_id: (item.mode, item.pixel_sha) for item in resolved}


def test_the_bound_input_defaults_to_selection_and_the_rest_to_picker():
    graph = _two_input_graph(bound="81")
    resolved = resolve_input_modes(graph, _inputs(graph), [])
    assert _modes(resolved) == {"76": (PICKER, None), "81": (SELECTION, None)}
    assert [item.title for item in resolved] == ["Load Image", "Load Image"]


def test_with_nothing_filled_by_a_run_the_first_input_is_selection():
    graph = _two_input_graph(bound=None)
    del graph["81"]["_meta"]
    resolved = resolve_input_modes(graph, _inputs(graph), [])
    assert _modes(resolved) == {"76": (SELECTION, None), "81": (PICKER, None)}
    # No title in the file: the class names it.
    assert resolved[1].title == "LoadImage"


def test_stored_modes_win_and_a_new_input_is_never_a_second_selection():
    graph = _two_input_graph()
    stored = [{"node_id": "76", "mode": FIXED, "pixel_sha": "abc"}]
    assert _modes(resolve_input_modes(graph, _inputs(graph), stored)) == {
        "76": (FIXED, "abc"),
        "81": (PICKER, None),
    }
    stored = [
        {"node_id": "76", "mode": SELECTION, "pixel_sha": None},
        {"node_id": "81", "mode": PICKER, "pixel_sha": None},
    ]
    assert _modes(resolve_input_modes(graph, _inputs(graph), stored))["76"] == (
        SELECTION,
        None,
    )


def test_a_setup_naming_only_nodes_the_file_lost_falls_back_to_defaults():
    graph = _two_input_graph(bound="81")
    stored = [{"node_id": "999", "mode": PICKER, "pixel_sha": None}]
    assert _modes(resolve_input_modes(graph, _inputs(graph), stored))["81"] == (
        SELECTION,
        None,
    )


def test_a_replaced_file_that_lost_its_selection_input_gets_a_default_one():
    graph = _two_input_graph(bound="81")
    stored = [
        {"node_id": "76", "mode": PICKER, "pixel_sha": None},
        {"node_id": "99", "mode": SELECTION, "pixel_sha": None},
    ]
    assert _modes(resolve_input_modes(graph, _inputs(graph), stored)) == {
        "76": (PICKER, None),
        "81": (SELECTION, None),
    }


def test_modes_are_keyed_on_the_files_own_spelling(tmp_path):
    (tmp_path / "Edit.json").write_text("{}", encoding="utf-8")
    assert comfyui_module._on_disk_name(str(tmp_path / "edit.json")) == "Edit.json"
    assert comfyui_module._on_disk_name(str(tmp_path / "Edit.json")) == "Edit.json"


def _list_endpoint():
    router = comfyui_module.create_router(MagicMock())
    return next(
        route.endpoint
        for route in router.routes
        if getattr(route, "path", None) == "/comfyui/workflows"
        and "GET" in route.methods
    )


def test_the_list_says_which_workflows_the_selection_pill_may_offer(
    tmp_path, monkeypatch
):
    graph = _two_input_graph()
    # A loader detection does not recognise, bound by the old dialog.
    unrecognised = workflow_bindings.migrate_placeholders(
        {**_t2i_graph(), "7": _node("MyPictureSource", image="{{image_path}}")}
    )[0]
    unbound = _two_input_graph(bound=None)
    for name, document in (
        ("edit.json", graph),
        ("unset.json", graph),
        ("unbound.json", unbound),
        ("t2i.json", _t2i_graph()),
        ("custom.json", unrecognised),
    ):
        (tmp_path / name).write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(comfyui_module, "_workflow_dirs", lambda: [("user", tmp_path)])
    stored = {
        "edit.json": [
            {"node_id": "76", "mode": PICKER, "pixel_sha": None},
            {"node_id": "81", "mode": FIXED, "pixel_sha": "abc"},
        ]
    }
    monkeypatch.setattr(comfyui_module, "input_modes_by_workflow", lambda *_: stored)
    comfyui_module._describe_workflow.cache_clear()

    listed = {
        item["name"]: item["has_selection_input"]
        for item in _list_endpoint()()["workflows"]
    }
    assert listed == {
        "edit.json": False,
        "unset.json": True,
        # Two inputs and no binding: the run route fills each by its mode.
        "unbound.json": True,
        "t2i.json": False,
        # A loader detection misses keeps its binding.
        "custom.json": True,
    }


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_the_list_does_not_read_a_named_pipe(tmp_path, monkeypatch):
    """Opening a named pipe to read waits for a writer, which would hold the
    request for good."""
    (tmp_path / "t2i.json").write_text(json.dumps(_t2i_graph()), encoding="utf-8")
    monkeypatch.setattr(comfyui_module, "_workflow_dirs", lambda: [("user", tmp_path)])
    comfyui_module._describe_workflow.cache_clear()

    with named_pipe(str(tmp_path / "pipe.json")) as freed:
        workflows = _list_endpoint()()["workflows"]

    assert freed == [], "the list opened the named pipe"
    assert {item["name"]: item["valid"] for item in workflows} == {
        "t2i.json": True,
        "pipe.json": False,
    }


# A document check_comfy_workflow lets through carrying an editor hint: it
# validates what is under `prompt`, so the envelope may hold anything. The
# hint is on the envelope, which is not the graph (#1482).
def _hinted_envelope() -> dict:
    return {"prompt": _t2i_graph(), "last_node_id": 9, "last_link_id": 12}


# The shape that cannot be imported at all - `check_comfy_workflow` refuses a
# top-level `last_node_id`, so this one only ever arrives as a picture's
# embedded metadata, where nothing validates it. An editor export truncated to
# its header, with a body that would read as a flat node map.
_HINTS_WITH_A_FLAT_BODY = {
    "last_node_id": 9,
    "last_link_id": 12,
    "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "m.ckpt"}},
    "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}},
}


def test_an_editor_hint_on_the_envelope_does_not_make_the_graph_an_editor_graph(
    import_route,
):
    """A guard on this change, not a fix of an older one.

    **`develop` gets this document right already**, by unwrapping `prompt`
    before it looks at `nodes`; what it could not survive is the naive
    conversion, where `is_api_format` is asked about the envelope, says
    "editor format" on the hint and sends a file with no node list to the UI
    reducer, which raises - stored, and filed under no topology at all. So
    this passes before the change and after it, and fails only for the
    version of it that sniffs the wrong object. Nothing this repository writes
    puts a hint on an envelope; `check_comfy_workflow` validates what is
    *inside* one, which is why such a file imports at all.
    """
    call, _user_dir, _built_in, _hub = import_route
    envelope = _hinted_envelope()

    check_comfy_workflow(envelope)  # it really does get this far
    assert is_api_format(envelope) is False  # the hint calls it the editor graph
    assert api_graph(envelope) == envelope["prompt"]  # the graph inside is not
    with pytest.raises(WorkflowGraphError):
        reduce_ui_graph(envelope)  # what filing it as an editor graph would do

    body = call(name="envelope", workflow=envelope)
    assert api_graph(manual_document(_hub, body["workflow_id"])) == envelope["prompt"]
    assert run_targets(envelope)["caption"] == [
        {"path": ["prompt", "2", "inputs", "text"], "template": None}
    ]


def test_a_file_that_carries_both_graphs_is_read_as_the_one_it_can_run(import_route):
    """The reachable document the readers used to disagree about (#1482).

    `check_comfy_workflow` validates the node list and never looks at
    `prompt`, so an editor file carrying a prompt chunk imports. On `develop`
    the node list won every question: it was filed under the editor graph's
    topology, `run_targets` filled nothing because "a UI-format file fills
    nothing", and a title came off the editor's own node ids - while the
    executable graph sat in the file unread. One sniff makes the wrapped
    prompt the answer to all three, which is the graph this file can actually
    run. **Two of the moved sites are pinned here and nowhere else**: revert
    `run_targets` or `_raw_node` and one of these fails.
    """
    call, _user_dir, _built_in, hub = import_route
    prompt = _t2i_graph()
    prompt["7"] = _node("LoadImage", image="a.png")
    prompt["7"]["_meta"] = {"title": "Run title"}
    document = {
        # One editor node, deliberately sharing id 7 with a different node of
        # the prompt chunk, so a title read off the wrong graph is visible.
        "nodes": [
            {
                "id": 7,
                "type": "LoadImage",
                "title": "Editor title",
                "widgets_values": ["a.png"],
            }
        ],
        "links": [],
        "prompt": prompt,
    }
    check_comfy_workflow(document)  # the node list is all it checks
    assert api_graph(document) is prompt

    body = call(name="both", workflow=document)
    assert api_graph(manual_document(hub, body["workflow_id"])) is not None
    assert run_targets(document)["image"] == [
        {"path": ["prompt", "7", "inputs", "image"], "template": None}
    ]
    assert node_title(document, "7", "LoadImage") == "Run title"


def test_the_hints_decide_the_format_for_every_reader_of_a_picture():
    """One sniff for the readers a picture's own metadata reaches.

    `is_comfy_workflow` accepts this document on its hints, so it is offered to
    the extractors with nothing having validated it. They used to look at
    `nodes` alone, call it the API format and walk it; `is_api_format` calls it
    the editor format. **Reading it as one is a deliberate narrowing**: the
    models it would have yielded are the ones a document nothing wrote would
    have yielded, and `tests/comfyui_workflows/expected_results.csv` holds the
    real files to the letter either way.
    """
    assert is_comfy_workflow(_HINTS_WITH_A_FLAT_BODY) is True
    with pytest.raises(NotAWorkflowError):
        check_comfy_workflow(_HINTS_WITH_A_FLAT_BODY)  # so it is never imported

    assert is_api_format(_HINTS_WITH_A_FLAT_BODY) is False
    assert extract_generation_info(_HINTS_WITH_A_FLAT_BODY)["models"] == []
    assert loaded_model_widgets(_HINTS_WITH_A_FLAT_BODY) == []
    assert api_graph(_HINTS_WITH_A_FLAT_BODY) is None
    # An editor document is one the hints alone can name, so there may be no
    # `nodes` to read a title out of, and looking must not raise.
    assert node_title({"last_node_id": 9}, "1", "SaveImage") == "SaveImage"

    # The controls: a real API graph and a real editor file each still read as
    # what they are.
    graph = _t2i_graph()
    assert is_api_format(graph) is True
    assert api_graph(graph) is graph
    editor = _load(UI_FIXTURES / "image_z_image_turbo.json")
    assert is_api_format(editor) is False
    assert extract_generation_info(editor)["models"] == [
        "z_image_turbo_bf16.safetensors"
    ]


def _card_input(label: str, mode: str = PICKER, pixel_sha=None) -> CardInput:
    return CardInput(
        slot_label=label,
        input_name="image",
        title=label,
        mode=mode,
        pixel_sha=pixel_sha,
        node_ids=(label,),
        class_type="LoadImage",
    )


def test_a_selection_routed_on_one_card_does_not_move_another_cards():
    """`routed` is asked of the card's own addresses (#1457 review, L8).

    A request spanning several cards names inputs of one of them; another
    card's stored Selection must not yield to an address it does not have.
    """
    other_card = [_card_input("subject", SELECTION), _card_input("reference")]
    requested = {("elsewhere", "image"): None}
    fills = resolve_fills(other_card, requested, {}, has_selection=True)
    assert [fill.how for fill in fills] == ["selection", None]
    # On the card that has the address, the stored Selection does yield.
    this_card = other_card + [_card_input("elsewhere")]
    fills = resolve_fills(this_card, requested, {}, has_selection=True)
    assert [fill.how for fill in fills] == [None, None, "selection"]


def test_an_original_stands_in_for_the_selection_and_spends_it():
    """A replay's original fills its input, and the picture goes nowhere else.

    Without the second half the lone rule sees one input still open and hands
    the replayed picture to the reference beside the one its original took.
    """
    subject, reference = ("subject", "image"), ("reference", "image")
    card = [_card_input("subject", SELECTION), _card_input("reference")]
    fills = resolve_fills(card, {}, {}, True, {subject: 7})
    assert [(fill.how, fill.picture_id) for fill in fills] == [
        ("original", 7),
        (None, None),
    ]
    # The request and a pin both come first.
    fills = resolve_fills(card, {subject: None}, {}, True, {subject: 7})
    assert [fill.how for fill in fills] == ["selection", None]
    pinned = [_card_input("subject", "fixed", "sha"), _card_input("reference")]
    fills = resolve_fills(pinned, {}, {"sha": 3}, True, {subject: 7, reference: 8})
    assert [(fill.how, fill.picture_id) for fill in fills] == [
        ("fixed", 3),
        ("original", 8),
    ]
    # Spent for a stored Selection too, not only for the lone rule: the
    # original is in one input, and the picture does not go in the other.
    swapped = [_card_input("subject"), _card_input("reference", SELECTION)]
    fills = resolve_fills(swapped, {}, {}, True, {subject: 7})
    assert [fill.how for fill in fills] == ["original", None]
    # With no original named, the same card takes the selection as it always did.
    fills = resolve_fills(swapped, {}, {}, True, {})
    assert [fill.how for fill in fills] == [None, "selection"]


def test_a_converted_graph_keeps_the_workflows_own_keys():
    """The editor workflow's output choice wins over one the conversion carried."""
    editor = {"nodes": [], "links": [], "pixlstash_output": "mine"}
    graph = {
        "1": {"class_type": "SaveImage", "inputs": {}},
        "pixlstash_output": "theirs",
    }
    assert with_converted_graph(editor, graph)["pixlstash_output"] == "mine"


# ===========================================================================
# Encoders that carry one prompt are one prompt
#
# A graph whose positive conditioning is several encoders carrying the same
# prompt (MiniMax H3's blank-picture step and its text-only step, both fed by
# one primitive) is ONE prompt everywhere PixlStash reads or writes one. Two
# encoders that carry different prompts stay no single prompt, and nothing is
# picked between them.
# ===========================================================================


def _combined_graph(first: dict, second: dict) -> dict:
    """A text to image graph whose positive is a combine of two encoders."""
    graph = _t2i_graph()
    graph["7"] = _node(
        "ConditioningCombine", conditioning_1=["2", 0], conditioning_2=["8", 0]
    )
    graph["8"] = _node("CLIPTextEncode", clip=["1", 1], **second)
    graph["2"]["inputs"] = {"clip": ["1", 1], **first}
    graph["4"]["inputs"]["positive"] = ["7", 0]
    return graph


def _shared_primitive_graph() -> dict:
    """Both encoders of the combine read one primitive's text."""
    graph = _combined_graph({"text": ["9", 0]}, {"text": ["9", 0]})
    graph["9"] = _node("PrimitiveStringMultiline", value="a cat")
    return graph


def test_encoders_reading_one_primitive_are_one_positive_prompt():
    graph = _shared_primitive_graph()
    found = detect_workflow_io(graph)
    assert (found.positive_prompts, found.positive_prompt_nodes) == (
        ("2", "8"),
        ("2", "8"),
    )
    assert found.ambiguities == ()
    # One path, not one per encoder: the primitive is written once.
    assert run_targets(graph)["caption"] == [
        {"path": ["9", "inputs", "value"], "template": None}
    ]


def test_encoders_holding_the_same_text_are_one_positive_prompt():
    graph = _combined_graph({"text": "a cat"}, {"text": "a cat"})
    found = detect_workflow_io(graph)
    assert found.positive_prompt_nodes == ("2", "8")
    assert found.ambiguities == ()
    assert run_targets(graph)["caption"] == [
        {"path": ["2", "inputs", "text"], "template": None},
        {"path": ["8", "inputs", "text"], "template": None},
    ]


def test_combined_encoders_with_different_prompts_are_no_single_prompt():
    graph = _combined_graph({"text": "a cat"}, {"text": "oil painting"})
    found = detect_workflow_io(graph)
    assert found.positive_prompt_nodes == ()
    assert found.ambiguities == ("2 positive prompts: 2, 8",)
    # Neither prompt is picked for the caption, and neither is for the recipe.
    assert run_targets(graph)["caption"] == []


def test_a_writer_fills_every_encoder_of_one_prompt_and_keeps_it_one():
    graph = _shared_primitive_graph()
    report = run_service.apply_prompts(graph, "a dog", None)
    assert (report["positive_settable"], report["positive_text"]) == (True, "a cat")
    assert report["unplaced"] == []
    assert (graph["2"]["inputs"]["text"], graph["8"]["inputs"]["text"]) == (
        "a dog",
        "a dog",
    )
    # Writing must not leave one encoder reading the primitive and the other
    # holding a literal: that reads as two prompts on the next detection.
    found = detect_workflow_io(graph)
    assert found.positive_prompt_nodes == ("2", "8")
    assert found.ambiguities == ()


def _paid_graph(**inputs):
    """A paid node: words in, picture out, no encoder and no sampler."""
    return {
        "1": {"class_type": "GeminiNanoBanana2V2", "inputs": inputs},
        "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}},
    }


@pytest.mark.parametrize(
    ("field", "negative_field"),
    [("prompt", "negative_prompt"), ("model.prompt", "model.negative_prompt")],
)
def test_a_node_that_makes_the_picture_itself_takes_the_prompt(field, negative_field):
    graph = _paid_graph(**{field: "a cat", negative_field: "blur", "model": "pro"})
    found = detect_workflow_io(graph)
    assert found.positive_prompts == found.negative_prompts == ("1",)
    assert found.positive_one_prompt and found.ambiguities == ()

    report = run_service.apply_prompts(graph, "a dog", "noise")
    assert report["unplaced"] == []
    assert graph["1"]["inputs"] == {
        field: "a dog",
        negative_field: "noise",
        "model": "pro",
    }


def test_words_a_sampler_never_reads_are_not_the_prompt():
    graph = {
        "1": _node("CLIPLoader", clip_name="qwen.safetensors"),
        "2": _node("TextEncodeQwenImageEditPlus", clip=["1", 0], prompt="a cat"),
        "3": _node("ConditioningZeroOut", conditioning=["2", 0]),
        "4": _node("KSampler", positive=["3", 0], negative=["3", 0], seed=1),
        "5": _node("SaveImage", images=["4", 0]),
    }
    assert detect_workflow_io(graph).positive_prompts == ()


def test_a_node_without_a_negative_prompt_has_none():
    found = detect_workflow_io(_paid_graph(**{"model.prompt": "a cat"}))
    assert (found.positive_prompts, found.negative_prompts) == (("1",), ())


def test_the_prompt_of_a_model_that_writes_the_prompt_is_not_the_pictures():
    graph = _paid_graph(prompt=["3", 0], image=["4", 0])
    graph["3"] = {"class_type": "ClaudeNode", "inputs": {"prompt": "Describe a cat"}}
    graph["4"] = {"class_type": "LoadImage", "inputs": {"image": "a.png"}}
    assert detect_workflow_io(graph).positive_prompts == ("1",)


def test_two_steps_with_a_prompt_each_are_left_alone():
    """A picture node and the video node after it. A run fills every prompt it
    finds, so finding both would put one text in two different steps."""
    graph = _paid_graph(prompt="make it move", image=["3", 0])
    graph["3"] = {"class_type": "FluxProNode", "inputs": {"prompt": "a cat"}}
    found = detect_workflow_io(graph)
    assert found.positive_prompts == found.negative_prompts == ()
    assert found.ambiguities == ("2 nodes hold a different prompt: 1, 3",)

    graph["3"]["inputs"]["prompt"] = "make it move"
    assert detect_workflow_io(graph).positive_prompts == ("1", "3")


def test_a_samplers_prompt_comes_before_a_nodes_own():
    """The words a sampler reads are the picture's; the detector's are not."""
    graph = {
        "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "a cat"}},
        "2": {"class_type": "KSampler", "inputs": {"positive": ["1", 0]}},
        "3": {
            "class_type": "GroundingDinoSAMSegment",
            "inputs": {"prompt": "face", "image": ["2", 0]},
        },
        "4": {"class_type": "SaveImage", "inputs": {"images": ["3", 0]}},
    }
    assert detect_workflow_io(graph).positive_prompts == ("1",)


def test_a_built_in_t2i_run_keeps_its_one_prompt_after_it_is_written():
    """Step 1 (blank picture) and steps 2 to 6 (text only) share one prompt."""
    graph = _load(BUILT_IN / "MiniMax H3 Image T2I (PixlStash).json")
    report = run_service.apply_prompts(graph, "A woman in a red coat.", None)
    assert report["positive_text"] is not None
    assert report["unplaced"] == []
    found = detect_workflow_io(graph)
    assert found.positive_prompt_nodes == ("22", "6")
    assert found.ambiguities == ()
    assert [
        graph[node]["inputs"]["prompt"] for node in found.positive_prompt_nodes
    ] == ["A woman in a red coat."] * 2


def test_the_built_in_blank_picture_is_read_as_no_picture():
    """EmptyImage feeds the blank step's encoder and nothing else, so the
    workflow is text to image with no picture input to fill."""
    graph = _load(BUILT_IN / "MiniMax H3 Image T2I (PixlStash).json")
    found = detect_workflow_io(graph)
    assert found.picture_inputs == ()
    assert found.workflow_type == "t2i"
    readers = [
        key
        for key, node in graph.items()
        if any(v == ["20", 0] for v in node["inputs"].values())
    ]
    assert readers == ["6"]


def _lightning_graph(
    title="Boolean (Enable Lightning LoRA)",
    lora="ref2v_turbo_4step.safetensors",
    saved=False,
):
    """ComfyUI's MiniMax H3 video templates: a boolean picks the model with the
    speed LoRA, and the steps, through two switches."""
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "h3.safetensors"}},
        "2": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": ["1", 0], "lora_name": lora, "strength_model": 1},
        },
        "3": {
            "class_type": "PrimitiveBoolean",
            "inputs": {"value": saved},
            "_meta": {"title": title},
        },
        "4": {
            "class_type": "ComfySwitchNode",
            "inputs": {"switch": ["3", 0], "on_false": ["1", 0], "on_true": ["2", 0]},
        },
        "5": {"class_type": "PrimitiveInt", "inputs": {"value": 20}},
        "6": {"class_type": "PrimitiveInt", "inputs": {"value": 4}},
        "7": {
            "class_type": "ComfySwitchNode",
            "inputs": {"switch": ["3", 0], "on_false": ["5", 0], "on_true": ["6", 0]},
        },
    }


@pytest.mark.parametrize("asked", [True, False])
def test_the_lightning_toggle_sets_the_speed_lora_switch(asked):
    graph = _lightning_graph(saved=not asked)
    report = run_service.apply_prompts(graph, None, None, lightning=asked)
    assert graph["3"]["inputs"]["value"] is asked
    assert report["lightning"] is True
    assert report["lightning_on"] is asked


def test_without_a_lightning_choice_the_switch_runs_as_saved():
    graph = _lightning_graph(saved=True)
    report = run_service.apply_prompts(graph, None, None)
    assert graph["3"]["inputs"]["value"] is True
    assert (report["lightning"], report["lightning_on"]) == (True, True)


def test_a_switch_for_a_lora_that_is_not_a_speed_lora_is_no_lightning_toggle():
    """Krea 2's "Enable LoRA?" switches a style LoRA in: the toggle leaves it."""
    graph = _lightning_graph(
        title="Boolean (Enable LoRA?)", lora="watercolour.safetensors"
    )
    report = run_service.apply_prompts(graph, None, None, lightning=True)
    assert graph["3"]["inputs"]["value"] is False
    assert (report["lightning"], report["lightning_on"]) == (False, False)
    # Named by the LoRA's file alone, it is one.
    graph = _lightning_graph(title="Boolean", lora="qwen_lightning_8steps.safetensors")
    assert run_service.apply_prompts(graph, None, None, lightning=True)["lightning_on"]
    # A word merely containing one is not: "distillation" is no distil LoRA.
    graph = _lightning_graph(
        title="Boolean", lora="textual_distillation_mix.safetensors"
    )
    assert not run_service.apply_prompts(graph, None, None, lightning=True)["lightning"]
    graph = _lightning_graph(
        title="Boolean", lora="minimax_h3_ref2v_4step_v0.1.safetensors"
    )
    assert run_service.apply_prompts(graph, None, None, lightning=True)["lightning"]
